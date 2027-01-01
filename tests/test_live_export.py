from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from fhir_extractor.live_export import (
    FhirClient,
    FhirError,
    export_patient_data,
    parse_scope_grants,
    parse_scope_search_params,
)
from fhir_extractor.render import render_export
from fhir_extractor.storage import create_export, load_manifest


def test_parse_scope_grants_handles_wildcards_and_filters() -> None:
    grants = parse_scope_grants(
        "openid fhirUser launch/patient patient/*.rs patient/Observation.r?category=laboratory"
    )

    assert grants["*"] == frozenset({"r", "s"})
    assert grants["Observation"] == frozenset({"r"})


def test_parse_scope_search_params_extracts_category_filters() -> None:
    filters = parse_scope_search_params(
        "patient/Observation.rs?category=http://loinc.org|123 "
        "patient/Observation.s?category=http://loinc.org|123 "
        "patient/Observation.rs?category=http://loinc.org|456"
    )

    assert filters == {
        "Observation": [
            {"category": "http://loinc.org|123"},
            {"category": "http://loinc.org|456"},
        ]
    }
    seen_authorization: list[str] = []
    seen_patient_params: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_authorization.append(request.headers["Authorization"])
        parameters = parse_qs(urlsplit(str(request.url)).query)
        seen_patient_params.append(parameters.get("patient", [""])[0])
        if parameters.get("page") == ["2"]:
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [{"resource": {"resourceType": "Observation", "id": "obs2"}}],
                },
            )
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "entry": [{"resource": {"resourceType": "Observation", "id": "obs1"}}],
                "link": [
                    {
                        "relation": "next",
                        "url": "https://example.test/fhir/R4/Observation?page=2",
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)
        bundles = list(client.search_pages("Observation", "patient-1"))

    assert len(bundles) == 2
    assert seen_authorization == ["Bearer token", "Bearer token"]
    assert seen_patient_params == ["patient-1", ""]


def test_cross_origin_requests_are_refused() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"resourceType": "Patient"})
        )
    ) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)

        assert client.is_same_origin("Practitioner/abc")
        assert not client.is_same_origin("https://other.example/fhir/R4/Patient/1")
        with pytest.raises(FhirError, match="different host"):
            client._request("GET", "https://other.example/fhir/R4/Patient/1", "test")


def test_export_patient_data_fetches_pages_references_and_attachments(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fhir/R4/Patient/patient-1":
            return httpx.Response(200, json={"resourceType": "Patient", "id": "patient-1"})
        if path == "/fhir/R4/Observation":
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "Observation",
                                "id": "obs1",
                                "status": "final",
                                "code": {"text": "Synthetic Test"},
                                "performer": [{"reference": "Practitioner/pr1"}],
                            }
                        }
                    ],
                },
            )
        if path == "/fhir/R4/DocumentReference":
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "DocumentReference",
                                "id": "doc1",
                                "status": "current",
                                "content": [
                                    {
                                        "attachment": {
                                            "contentType": "text/plain",
                                            "title": "Note",
                                            "url": "https://example.test/fhir/R4/Binary/b1",
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        if path == "/fhir/R4/Practitioner/pr1":
            return httpx.Response(
                200,
                json={"resourceType": "Practitioner", "id": "pr1"},
            )
        if path == "/fhir/R4/Binary/b1":
            return httpx.Response(
                200,
                json={
                    "resourceType": "Binary",
                    "id": "b1",
                    "contentType": "text/plain",
                    "data": "U3ludGhldGljIG5vdGU=",
                },
            )
        return httpx.Response(404, json={"resourceType": "OperationOutcome"})

    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)
        result = export_patient_data(
            client=client,
            patient_id="patient-1",
            scope=("patient/Patient.rs patient/Observation.rs patient/DocumentReference.rs"),
            staging_dir=staging,
        )

    assert result.resource_total == 5
    assert result.resource_counts == {
        "Binary": 1,
        "DocumentReference": 1,
        "Observation": 1,
        "Patient": 1,
        "Practitioner": 1,
    }
    assert (staging / "Observation-page-1.json").is_file()
    assert (staging / "Reference-Practitioner-pr1.json").is_file()
    assert (staging / "Attachment-Binary-b1.json").is_file()

    export = create_export(
        staging,
        tmp_path / "data",
        "Synthetic",
        source_kind="smart-on-fhir",
        extra_warnings=list(result.warnings),
    )
    manifest = load_manifest(export.export_dir)
    assert manifest["source_kind"] == "smart-on-fhir"
    assert any(attachment["resource"] == "Binary/b1" for attachment in manifest["attachments"])

    rendered = render_export(export.export_dir, tmp_path / "markdown")
    document_name = next(name for name in rendered.markdown_files if "Document" in name)
    document = (tmp_path / "markdown" / document_name).read_text(encoding="utf-8")
    assert "Open the original attachment" in document
    assert "Synthetic note" not in document


def test_export_uses_scope_category_filters_and_skips_operation_outcomes(
    tmp_path: Path,
) -> None:
    seen_categories: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fhir/R4/Patient/patient-1":
            return httpx.Response(200, json={"resourceType": "Patient", "id": "patient-1"})
        if request.url.path == "/fhir/R4/Observation":
            parameters = parse_qs(urlsplit(str(request.url)).query)
            category = parameters.get("category", [""])[0]
            seen_categories.append(category)
            if category.endswith("vital-signs"):
                return httpx.Response(
                    200,
                    json={
                        "resourceType": "Bundle",
                        "entry": [
                            {
                                "resource": {
                                    "resourceType": "OperationOutcome",
                                    "issue": [{"diagnostics": "Synthetic category warning"}],
                                }
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "Observation",
                                "id": "lab1",
                                "status": "final",
                                "code": {"text": "Lab"},
                            }
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)
        result = export_patient_data(
            client=client,
            patient_id="patient-1",
            scope=(
                "patient/Patient.rs "
                "patient/Observation.rs?category=http://terminology.hl7.org/"
                "CodeSystem/observation-category|laboratory "
                "patient/Observation.rs?category=http://terminology.hl7.org/"
                "CodeSystem/observation-category|vital-signs"
            ),
            staging_dir=tmp_path / "staging",
        )

    assert any(category.endswith("laboratory") for category in seen_categories)
    assert any(category.endswith("vital-signs") for category in seen_categories)
    assert result.resource_counts == {"Patient": 1, "Observation": 1}
    assert any("Synthetic category warning" in warning for warning in result.warnings)
    assert (tmp_path / "staging" / "Observation-search-1-page-1.json").is_file()
    assert (tmp_path / "staging" / "Observation-search-2-page-1.json").is_file()


def test_export_uses_subject_parameter_for_specimen(tmp_path: Path) -> None:
    seen_params: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fhir/R4/Patient/patient-1":
            return httpx.Response(200, json={"resourceType": "Patient", "id": "patient-1"})
        if request.url.path == "/fhir/R4/Specimen":
            seen_params.append(parse_qs(urlsplit(str(request.url)).query))
            return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)
        export_patient_data(
            client=client,
            patient_id="patient-1",
            scope="patient/Patient.rs patient/Specimen.rs",
            staging_dir=tmp_path / "staging",
        )

    assert seen_params[0]["subject"] == ["Patient/patient-1"]
    assert "patient" not in seen_params[0]


def test_export_patient_data_warns_on_unauthorized_search(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fhir/R4/Patient/patient-1":
            return httpx.Response(200, json={"resourceType": "Patient", "id": "patient-1"})
        if request.url.path == "/fhir/R4/Observation":
            return httpx.Response(
                403,
                json={
                    "resourceType": "OperationOutcome",
                    "issue": [{"diagnostics": "Not authorized"}],
                },
            )
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = FhirClient("https://example.test/fhir/R4/", "token", client=http_client)
        result = export_patient_data(
            client=client,
            patient_id="patient-1",
            scope="patient/Patient.rs patient/Observation.rs patient/Condition.rs",
            staging_dir=tmp_path / "staging",
        )

    assert result.resource_total == 1
    assert any("Observation.search" in warning for warning in result.warnings)
    assert json.loads((tmp_path / "staging" / "Patient-read.json").read_text())
