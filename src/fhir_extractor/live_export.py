"""Read-only patient-compartment export from a SMART on FHIR server."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

import httpx

from fhir_extractor.naming import safe_filename
from fhir_extractor.records import JsonObject

DEFAULT_PATIENT_RESOURCE_TYPES = (
    "AllergyIntolerance",
    "CarePlan",
    "CareTeam",
    "Condition",
    "Coverage",
    "Device",
    "DiagnosticReport",
    "DocumentReference",
    "Encounter",
    "ExplanationOfBenefit",
    "Goal",
    "Immunization",
    "Media",
    "MedicationDispense",
    "MedicationRequest",
    "Observation",
    "Procedure",
    "QuestionnaireResponse",
    "RelatedPerson",
    "ServiceRequest",
    "Specimen",
)

REFERENCE_RESOURCE_TYPES = frozenset(
    {
        "Binary",
        "Location",
        "Medication",
        "Organization",
        "Practitioner",
        "PractitionerRole",
        "Provenance",
    }
)

SEARCH_PATIENT_PARAMS = {
    "Specimen": "subject",
}


class FhirError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class LiveExportResult:
    resource_total: int
    resource_counts: dict[str, int]
    warnings: tuple[str, ...]


class FhirClient:
    """Small read-only FHIR client that never sends credentials cross-origin."""

    def __init__(
        self,
        fhir_base_url: str,
        access_token: str,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = f"{fhir_base_url.rstrip('/')}/"
        self._access_token = access_token
        self._client = client or httpx.Client(timeout=60.0)
        self._owns_client = client is None

    def __enter__(self) -> FhirClient:
        return self

    def __exit__(self, *args: object) -> None:
        if self._owns_client:
            self._client.close()

    def read_resource(self, resource_type: str, resource_id: str) -> JsonObject:
        url = f"{self.base_url}{resource_type}/{quote(resource_id, safe='')}"
        response = self._request("GET", url, action=f"{resource_type}.read")
        resource = _json_object(response, f"{resource_type}.read")
        if resource.get("resourceType") != resource_type:
            raise FhirError(f"{resource_type}.read returned a different resource type.")
        return resource

    def search_pages(
        self,
        resource_type: str,
        patient_id: str,
        extra_params: dict[str, str] | None = None,
        patient_param: str = "patient",
    ) -> Iterator[JsonObject]:
        """Yield every Bundle page for a patient search."""

        next_url: str | None = f"{self.base_url}{resource_type}"
        patient_value = patient_id if patient_param == "patient" else f"Patient/{patient_id}"
        params: dict[str, str] | None = {
            patient_param: patient_value,
            "_count": "100",
            **(extra_params or {}),
        }
        seen_urls: set[str] = set()
        while next_url is not None:
            if next_url in seen_urls:
                raise FhirError(f"{resource_type} search returned a pagination loop.")
            seen_urls.add(next_url)
            response = self._request(
                "GET",
                next_url,
                params=params,
                action=f"{resource_type}.search",
            )
            bundle = _json_object(response, f"{resource_type}.search")
            if bundle.get("resourceType") != "Bundle":
                raise FhirError(f"{resource_type}.search did not return a Bundle.")
            yield bundle
            next_url = _next_link(bundle)
            if next_url is not None:
                next_url = urljoin(self.base_url, next_url)
                self._ensure_same_origin(next_url)
            params = None

    def is_same_origin(self, url: str) -> bool:
        parsed = urlsplit(url)
        if not parsed.scheme and not parsed.netloc:
            return True
        try:
            self._ensure_same_origin(url)
        except FhirError:
            return False
        return True

    def _request(
        self,
        method: str,
        url: str,
        action: str,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        self._ensure_same_origin(url)
        headers = {
            "Accept": "application/fhir+json",
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": "fhir-extractor/0.1.0",
        }
        response: httpx.Response | None = None
        for attempt in range(3):
            try:
                response = self._client.request(method, url, params=params, headers=headers)
            except httpx.HTTPError as error:
                raise FhirError(f"{action} could not reach the FHIR server.") from error
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                time.sleep(2**attempt)
                continue
            break
        if response is None:
            raise FhirError(f"{action} did not receive a response.")
        if not response.is_success:
            raise FhirError(_http_error_message(response, action), response.status_code)
        return response

    def _ensure_same_origin(self, url: str) -> None:
        base = urlsplit(self.base_url)
        target = urlsplit(url)
        if target.scheme != "https" or base.scheme != "https":
            raise FhirError("Only HTTPS FHIR requests are allowed.")
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            raise FhirError("Refusing to send credentials to a different host.")


def export_patient_data(
    client: FhirClient,
    patient_id: str,
    scope: str,
    staging_dir: Path,
    resource_types: list[str] | None = None,
) -> LiveExportResult:
    """Download a patient compartment into raw JSON files for create_export()."""

    staging_dir.mkdir(parents=True, exist_ok=True)
    selected = set(_select_resource_types(scope, resource_types))
    resources: list[JsonObject] = []
    known_identities: set[str] = set()
    aliases: dict[str, str] = {}
    counts: Counter[str] = Counter()
    warnings: list[str] = []

    if "Patient" in selected:
        try:
            patient = client.read_resource("Patient", patient_id)
            _write_json(staging_dir, "Patient-read.json", patient)
            _track_resource(patient, resources, known_identities, counts)
        except FhirError as error:
            if error.status_code == 401:
                raise
            warnings.append(f"Patient.read failed: {error}; skipped")

    for resource_type in sorted(selected - {"Patient"} - REFERENCE_RESOURCE_TYPES):
        try:
            filters = parse_scope_search_params(scope).get(resource_type, [])
            search_params = filters or [{}]
            for search_index, filter_params in enumerate(search_params, start=1):
                for page_number, bundle in enumerate(
                    client.search_pages(
                        resource_type,
                        patient_id,
                        filter_params,
                        patient_param=SEARCH_PATIENT_PARAMS.get(resource_type, "patient"),
                    ),
                    start=1,
                ):
                    filename = (
                        f"{resource_type}-page-{page_number}.json"
                        if len(search_params) == 1
                        else f"{resource_type}-search-{search_index}-page-{page_number}.json"
                    )
                    _write_json(staging_dir, filename, bundle)
                    _collect_bundle_resources(
                        bundle,
                        resources,
                        known_identities,
                        aliases,
                        counts,
                        warnings,
                        resource_type,
                    )
        except FhirError as error:
            if error.status_code in {400, 403, 404}:
                warnings.append(
                    f"{resource_type}.search was unavailable or not authorized: {error}; skipped"
                )
                continue
            raise

    _fetch_referenced_resources(
        client, staging_dir, resources, known_identities, aliases, counts, warnings
    )
    _fetch_attachment_binaries(client, staging_dir, resources, known_identities, counts, warnings)

    return LiveExportResult(
        resource_total=sum(counts.values()),
        resource_counts=dict(sorted(counts.items())),
        warnings=tuple(_summarize_warnings(warnings)),
    )


def _summarize_warnings(warnings: list[str]) -> list[str]:
    unauthorized_types: list[str] = []
    other: list[str] = []
    marker = ".search: some sub-resources were not authorized and were omitted"
    for warning in warnings:
        if warning.endswith(marker):
            unauthorized_types.append(warning.removesuffix(marker))
        else:
            other.append(warning)
    if unauthorized_types:
        other.append(
            "Some sub-resources were not authorized and were omitted for: "
            + ", ".join(sorted(set(unauthorized_types)))
        )
    return other


def parse_scope_grants(scope: str) -> dict[str, frozenset[str]]:
    """Parse patient SMART v2 scopes into resource-type permissions."""

    grants: dict[str, set[str]] = {}
    for value in scope.split():
        match = re.fullmatch(r"patient/([^.]+)\.([a-z]+)(?:\?.*)?", value)
        if match is None:
            continue
        resource_type, permissions = match.groups()
        grants.setdefault(resource_type, set()).update(permissions)
    return {resource_type: frozenset(values) for resource_type, values in grants.items()}


def parse_scope_search_params(scope: str) -> dict[str, list[dict[str, str]]]:
    """Extract query filters from scoped SMART v2 search permissions."""

    filters: dict[str, dict[tuple[tuple[str, str], ...], None]] = {}
    for value in scope.split():
        match = re.fullmatch(r"patient/([^.]+)\.[a-z]+\?(.+)", value)
        if match is None:
            continue
        resource_type, raw_query = match.groups()
        query = tuple(sorted(parse_qsl(raw_query, keep_blank_values=True)))
        if query:
            filters.setdefault(resource_type, {})[query] = None
    return {
        resource_type: [dict(query) for query in query_filters]
        for resource_type, query_filters in filters.items()
    }


def _select_resource_types(
    scope: str,
    requested: list[str] | None,
) -> list[str]:
    grants = parse_scope_grants(scope)
    if not grants:
        raise FhirError("The access token did not include any patient read/search scopes.")
    if requested:
        return sorted(set(requested))
    selected = {
        resource_type
        for resource_type, permissions in grants.items()
        if "s" in permissions and resource_type != "*"
    }
    if "*" in grants and "s" in grants["*"]:
        selected.update(DEFAULT_PATIENT_RESOURCE_TYPES)
    if "r" in grants.get("Patient", frozenset()) or "s" in grants.get("Patient", frozenset()):
        selected.add("Patient")
    return sorted(selected)


def _collect_bundle_resources(
    bundle: JsonObject,
    resources: list[JsonObject],
    known_identities: set[str],
    aliases: dict[str, str],
    counts: Counter[str],
    warnings: list[str] | None = None,
    resource_type: str = "",
) -> None:
    entries = bundle.get("entry", [])
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource")
        if not isinstance(resource, dict):
            continue
        resource = cast(JsonObject, resource)
        if resource.get("resourceType") == "OperationOutcome":
            if warnings is not None:
                warning = _operation_outcome_warning(resource_type, resource)
                if warning and warning not in warnings:
                    warnings.append(warning)
            continue
        identity = _identity(resource)
        full_url = entry.get("fullUrl")
        if isinstance(full_url, str) and identity:
            aliases[full_url] = identity
        _track_resource(resource, resources, known_identities, counts)


def _track_resource(
    resource: JsonObject,
    resources: list[JsonObject],
    known_identities: set[str],
    counts: Counter[str],
) -> None:
    resource_type = resource.get("resourceType")
    if not isinstance(resource_type, str) or resource_type == "OperationOutcome":
        return
    identity = _identity(resource)
    if identity is not None:
        if identity in known_identities:
            return
        known_identities.add(identity)
    resources.append(resource)
    counts[resource_type] += 1


def _fetch_referenced_resources(
    client: FhirClient,
    staging_dir: Path,
    resources: list[JsonObject],
    known_identities: set[str],
    aliases: dict[str, str],
    counts: Counter[str],
    warnings: list[str],
) -> None:
    queue: deque[str] = deque(_iter_references(resources, aliases))
    queued = set(queue)
    fetched = 0
    while queue:
        target = queue.popleft()
        if target in known_identities or target in aliases:
            continue
        parsed = _parse_resource_reference(client, target)
        if parsed is None:
            continue
        resource_type, resource_id = parsed
        identity = f"{resource_type}/{resource_id}"
        if identity in known_identities:
            continue
        try:
            resource = client.read_resource(resource_type, resource_id)
        except FhirError as error:
            if error.status_code == 401:
                raise
            warnings.append(f"{identity}: referenced resource could not be read: {error}")
            continue
        _write_json(
            staging_dir,
            f"Reference-{resource_type}-{resource_id}.json",
            resource,
        )
        _track_resource(resource, resources, known_identities, counts)
        fetched += 1
        for reference in _iter_references([resource], aliases):
            if reference not in queued:
                queued.add(reference)
                queue.append(reference)
        if fetched >= 500:
            warnings.append("Stopped after fetching 500 referenced resources.")
            break


def _fetch_attachment_binaries(
    client: FhirClient,
    staging_dir: Path,
    resources: list[JsonObject],
    known_identities: set[str],
    counts: Counter[str],
    warnings: list[str],
) -> None:
    for resource in list(resources):
        resource_type = resource.get("resourceType")
        if resource_type not in {"DocumentReference", "Media", "DiagnosticReport"}:
            continue
        for attachment in _iter_attachments(resource):
            url = attachment.get("url")
            if not isinstance(url, str) or not url:
                continue
            binary_id = _binary_id_from_url(client, url)
            if binary_id is None:
                warnings.append(
                    f"{resource_type}/{resource.get('id', '<no id>')}: "
                    "attachment URL is not a same-origin FHIR Binary reference; skipped"
                )
                continue
            identity = f"Binary/{binary_id}"
            if identity in known_identities:
                continue
            try:
                binary = client.read_resource("Binary", binary_id)
            except FhirError as error:
                if error.status_code == 401:
                    raise
                warnings.append(f"{identity}: attachment could not be read: {error}")
                continue
            _write_json(staging_dir, f"Attachment-{identity.replace('/', '-')}.json", binary)
            _track_resource(binary, resources, known_identities, counts)


def _iter_attachments(resource: JsonObject) -> Iterator[JsonObject]:
    resource_type = resource.get("resourceType")
    if resource_type == "DocumentReference":
        content_items = resource.get("content", [])
        if isinstance(content_items, list):
            for item in content_items:
                if isinstance(item, dict):
                    attachment = item.get("attachment")
                    if isinstance(attachment, dict):
                        yield cast(JsonObject, attachment)
    elif resource_type == "Media":
        content = resource.get("content")
        if isinstance(content, dict):
            yield cast(JsonObject, content)
    elif resource_type == "DiagnosticReport":
        presented_forms = resource.get("presentedForm", [])
        if isinstance(presented_forms, list):
            for attachment in presented_forms:
                if isinstance(attachment, dict):
                    yield cast(JsonObject, attachment)


def _binary_id_from_url(client: FhirClient, url: str) -> str | None:
    if not client.is_same_origin(url):
        return None
    path = urlsplit(url).path.rstrip("/")
    parts = path.split("/")
    if len(parts) >= 2 and parts[-2] == "Binary":
        return parts[-1]
    return None


def _iter_references(
    resources: list[JsonObject],
    aliases: dict[str, str],
) -> Iterator[str]:
    seen: set[str] = set()

    def visit(value: object) -> Iterator[str]:
        if isinstance(value, dict):
            reference = value.get("reference")
            if isinstance(reference, str) and reference not in aliases and reference not in seen:
                seen.add(reference)
                yield reference
            for nested in value.values():
                yield from visit(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from visit(nested)

    for resource in resources:
        yield from visit(resource)


def _parse_resource_reference(
    client: FhirClient,
    reference: str,
) -> tuple[str, str] | None:
    if reference.startswith("#") or reference.startswith("urn:"):
        return None
    if not client.is_same_origin(reference):
        return None
    path = urlsplit(reference).path.rstrip("/")
    parts = path.split("/")
    if len(parts) < 2:
        return None
    match = re.fullmatch(
        r"([A-Za-z]+)/([A-Za-z0-9.-]{1,64})",
        f"{parts[-2]}/{parts[-1]}",
    )
    if match is None:
        return None
    resource_type, resource_id = match.groups()
    if resource_type not in REFERENCE_RESOURCE_TYPES:
        return None
    return resource_type, resource_id


def _identity(resource: JsonObject) -> str | None:
    resource_type = resource.get("resourceType")
    resource_id = resource.get("id")
    if isinstance(resource_type, str) and isinstance(resource_id, str):
        return f"{resource_type}/{resource_id}"
    return None


def _next_link(bundle: JsonObject) -> str | None:
    links = bundle.get("link", [])
    if not isinstance(links, list):
        return None
    for link in links:
        if isinstance(link, dict) and link.get("relation") == "next":
            url = link.get("url")
            if isinstance(url, str) and url:
                return url
    return None


def _write_json(directory: Path, filename: str, value: object) -> None:
    path = directory / safe_filename(filename)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _json_object(response: httpx.Response, action: str) -> JsonObject:
    try:
        value = response.json()
    except ValueError as error:
        raise FhirError(f"{action} did not return valid JSON.") from error
    if not isinstance(value, dict):
        raise FhirError(f"{action} did not return a JSON object.")
    return cast(JsonObject, value)


def _operation_outcome_warning(
    resource_type: str,
    payload: JsonObject,
) -> str | None:
    suppressed = False
    messages: list[str] = []
    issues = payload.get("issue", [])
    if not isinstance(issues, list):
        return None
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        code = issue.get("code")
        details = issue.get("details")
        text = ""
        if isinstance(details, dict) and isinstance(details.get("text"), str):
            text = details["text"]
        elif isinstance(issue.get("diagnostics"), str):
            text = issue["diagnostics"]
        if code == "suppressed":
            suppressed = True
        elif code not in {"processing", "informational", "success"} and text:
            messages.append(text)
    if suppressed:
        return f"{resource_type}.search: some sub-resources were not authorized and were omitted"
    if messages:
        return f"{resource_type}.search: {'; '.join(dict.fromkeys(messages))}"
    return None


def _operation_outcome_message(payload: JsonObject) -> str:
    issues = payload.get("issue", [])
    if not isinstance(issues, list):
        return ""
    messages: list[str] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        details = issue.get("details")
        if isinstance(details, dict) and isinstance(details.get("text"), str):
            messages.append(details["text"])
        elif isinstance(issue.get("diagnostics"), str):
            messages.append(issue["diagnostics"])
    return "; ".join(messages)


def _http_error_message(response: httpx.Response, action: str) -> str:
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        if payload.get("resourceType") == "OperationOutcome":
            detail = _operation_outcome_message(payload)
        else:
            error = payload.get("error")
            description = payload.get("error_description")
            detail = ": ".join(
                item for item in (error, description) if isinstance(item, str) and item
            )
    suffix = f": {detail[:300]}" if detail else ""
    return f"{action} failed with HTTP {response.status_code}{suffix}"
