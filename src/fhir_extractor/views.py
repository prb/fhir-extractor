"""Presentation models derived from raw FHIR resources."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fhir_extractor.formatters import (
    as_dict,
    as_list,
    as_string,
    codeable_text,
    format_human_name,
    format_period,
    format_quantity,
    format_range,
    format_reference,
    format_value,
    inline_attachment_text,
    json_code,
)
from fhir_extractor.naming import NoteDescription
from fhir_extractor.records import JsonObject, ResourceRecord
from fhir_extractor.storage import AttachmentData


@dataclass(frozen=True, slots=True)
class Row:
    label: str
    value: str


@dataclass(frozen=True, slots=True)
class CodingRow:
    field_name: str
    system: str
    code: str
    display: str
    version: str


@dataclass(frozen=True, slots=True)
class RangeRow:
    name: str
    value: str
    range_type: str
    applies_to: str
    age: str


@dataclass(frozen=True, slots=True)
class NoteView:
    author: str
    time: str
    text: str


@dataclass(frozen=True, slots=True)
class ComponentView:
    title: str
    rows: list[Row]
    ranges: list[RangeRow]
    codings: list[CodingRow]
    notes: list[NoteView] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ObservationView:
    title: str
    rows: list[Row]
    ranges: list[RangeRow]
    codings: list[CodingRow]
    notes: list[NoteView]
    components: list[ComponentView]

    @property
    def has_content(self) -> bool:
        return bool(self.rows or self.ranges or self.codings or self.notes or self.components)


@dataclass(frozen=True, slots=True)
class ReportResult:
    target: str
    title: str
    value: str
    interpretation: str
    reference_range: str
    status: str
    effective: str


@dataclass(frozen=True, slots=True)
class DiagnosticReportView:
    title: str
    rows: list[Row]
    codings: list[CodingRow]
    results: list[ReportResult]
    conclusion: str
    conclusion_codings: list[CodingRow]


@dataclass(frozen=True, slots=True)
class DocumentContentView:
    title: str
    content_type: str
    text: str
    attachment_path: str
    url: str


@dataclass(frozen=True, slots=True)
class DocumentReferenceView:
    title: str
    rows: list[Row]
    codings: list[CodingRow]
    contents: list[DocumentContentView]


@dataclass(frozen=True, slots=True)
class GenericField:
    name: str
    rendered: str
    is_code: bool


@dataclass(frozen=True, slots=True)
class GenericView:
    title: str
    rows: list[Row]
    fields: list[GenericField] = field(default_factory=list)


def describe_resource(
    record: ResourceRecord,
    registry: dict[str, JsonObject],
) -> NoteDescription:
    """Choose factual, resource-specific titles, dates, and Obsidian properties."""

    resource = record.resource
    resource_type = record.resource_type
    title = _resource_title(resource)
    clinical_date: str | None = None
    tags = ["health/record", f"health/{_tag_component(resource_type)}"]
    properties: dict[str, object] = {}

    status = as_string(resource.get("status"))
    if status:
        properties["status"] = status

    if resource_type == "Observation":
        title = _observation_title(resource)
        clinical_date = _first_string(resource, "effectiveDateTime", "issued")
        if clinical_date is None:
            clinical_date = _period_start(resource.get("effectivePeriod"))
        categories = _codeable_list_text(resource.get("category"))
        if categories:
            properties["category"] = categories
        if _has_category(resource, "laboratory"):
            tags.append("health/lab")
            if "lab" not in title.casefold():
                title = f"{title} Lab"
        _add_observation_properties(resource, properties)
    elif resource_type == "DiagnosticReport":
        title = _with_suffix(codeable_text(resource.get("code")) or "Diagnostic Report", "Report")
        clinical_date = _first_string(resource, "effectiveDateTime", "issued")
        if clinical_date is None:
            clinical_date = _period_start(resource.get("effectivePeriod"))
        categories = _codeable_list_text(resource.get("category"))
        if categories:
            properties["category"] = categories
    elif resource_type == "Encounter":
        title = _encounter_title(resource)
        clinical_date = _period_start(resource.get("period"))
        properties["encounter_status"] = status
        service_type = codeable_text(resource.get("serviceType"))
        if service_type:
            properties["service_type"] = service_type
    elif resource_type == "DocumentReference":
        clinical_date = _document_date(resource, registry)
        title = _document_title(resource, registry)
        doc_status = as_string(resource.get("docStatus"))
        if doc_status:
            properties["document_status"] = doc_status
    elif resource_type == "Patient":
        title = _patient_title(resource)
        birth_date = as_string(resource.get("birthDate"))
        if birth_date:
            properties["birth_date"] = birth_date
        gender = as_string(resource.get("gender"))
        if gender:
            properties["gender"] = gender
    elif resource_type == "Condition":
        title = codeable_text(resource.get("code")) or "Condition"
        clinical_date = _first_string(resource, "onsetDateTime", "recordedDate")
        clinical_status = codeable_text(resource.get("clinicalStatus"))
        if clinical_status:
            properties["clinical_status"] = clinical_status
    elif resource_type == "MedicationRequest":
        title = _medication_title(resource)
        clinical_date = as_string(resource.get("authoredOn"))
        intent = as_string(resource.get("intent"))
        if intent:
            properties["intent"] = intent
    elif resource_type == "MedicationStatement":
        title = _medication_title(resource)
        clinical_date = _first_string(resource, "effectiveDateTime", "dateAsserted")
    elif resource_type == "Immunization":
        title = codeable_text(resource.get("vaccineCode")) or "Immunization"
        clinical_date = _first_string(resource, "occurrenceDateTime", "recorded")
    elif resource_type == "AllergyIntolerance":
        title = codeable_text(resource.get("code")) or "Allergy or Intolerance"
        clinical_date = _first_string(resource, "onsetDateTime", "recordedDate")
        criticality = as_string(resource.get("criticality"))
        if criticality:
            properties["criticality"] = criticality
    elif resource_type == "Procedure":
        title = codeable_text(resource.get("code")) or "Procedure"
        clinical_date = _first_string(resource, "performedDateTime")
        if clinical_date is None:
            clinical_date = _period_start(resource.get("performedPeriod"))

    if not title:
        title = resource_type
    return NoteDescription(
        record=record,
        title=title,
        clinical_date=clinical_date,
        tags=tuple(dict.fromkeys(tags)),
        properties=properties,
    )


def build_observation_view(
    resource: JsonObject,
    registry: dict[str, JsonObject],
) -> ObservationView:
    title = _observation_title(resource)
    rows = _observation_rows(resource, registry)
    ranges = _reference_ranges(resource.get("referenceRange"))
    codings = _coding_rows(
        resource,
        ("code", "category", "interpretation", "method", "bodySite", "dataAbsentReason"),
    )
    notes = _notes(resource.get("note"))
    components: list[ComponentView] = []
    for component in _dict_items(resource.get("component")):
        component_title = codeable_text(component.get("code")) or "Component"
        components.append(
            ComponentView(
                title=component_title,
                rows=_observation_rows(component, registry, include_context=False),
                ranges=_reference_ranges(component.get("referenceRange")),
                codings=_coding_rows(
                    component,
                    ("code", "interpretation", "dataAbsentReason"),
                ),
            )
        )
    return ObservationView(title, rows, ranges, codings, notes, components)


def build_diagnostic_report_view(
    resource: JsonObject,
    registry: dict[str, JsonObject],
) -> DiagnosticReportView:
    title = _with_suffix(codeable_text(resource.get("code")) or "Diagnostic Report", "Report")
    rows = _rows(
        ("Status", as_string(resource.get("status"))),
        ("Category", _join_text(_codeable_list_text(resource.get("category")))),
        ("Effective", _effective_text(resource)),
        ("Issued", as_string(resource.get("issued"))),
        ("Performers", _reference_list_text(resource.get("performer"), registry)),
        (
            "Results interpreters",
            _reference_list_text(resource.get("resultsInterpreter"), registry),
        ),
        ("Encounter", _reference_list_text(resource.get("encounter"), registry)),
        ("Specimens", _reference_list_text(resource.get("specimen"), registry)),
    )
    results: list[ReportResult] = []
    for result_reference in _dict_items(resource.get("result")):
        reference = as_string(result_reference.get("reference"))
        target = _resolve_reference(result_reference, registry)
        observation = target or {}
        results.append(
            ReportResult(
                target=reference or "",
                title=_observation_title(observation)
                if observation
                else format_reference(result_reference),
                value=_observation_value_text(observation) if observation else "",
                interpretation=_join_text(_codeable_list_text(observation.get("interpretation"))),
                reference_range=_reference_range_summary(observation.get("referenceRange")),
                status=as_string(observation.get("status")) or "",
                effective=_effective_text(observation),
            )
        )
    return DiagnosticReportView(
        title=title,
        rows=rows,
        codings=_coding_rows(resource, ("code", "category", "conclusionCode")),
        results=results,
        conclusion=as_string(resource.get("conclusion")) or "",
        conclusion_codings=_coding_rows(resource, ("conclusionCode",)),
    )


def build_document_reference_view(
    resource: JsonObject,
    registry: dict[str, JsonObject],
    attachments: dict[tuple[str, int], AttachmentData],
) -> DocumentReferenceView:
    title = _document_title(resource, registry)
    context = as_dict(resource.get("context")) or {}
    rows = _rows(
        ("Status", as_string(resource.get("status"))),
        ("Document status", as_string(resource.get("docStatus"))),
        ("Type", codeable_text(resource.get("type"))),
        ("Category", _join_text(_codeable_list_text(resource.get("category")))),
        ("Date", as_string(resource.get("date"))),
        ("Authors", _reference_list_text(resource.get("author"), registry)),
        ("Authenticator", _reference_list_text(resource.get("authenticator"), registry)),
        ("Custodian", _reference_list_text(resource.get("custodian"), registry)),
        ("Description", as_string(resource.get("description"))),
        ("Encounter", _reference_list_text(context.get("encounter"), registry)),
        ("Context period", format_period(context.get("period"))),
        ("Facility", codeable_text(context.get("facilityType"))),
        ("Practice setting", codeable_text(context.get("practiceSetting"))),
        ("Security labels", _join_text(_codeable_list_text(resource.get("securityLabel")))),
    )
    contents: list[DocumentContentView] = []
    identity = _identity(resource)
    for index, content in enumerate(_dict_items(resource.get("content"))):
        attachment = as_dict(content.get("attachment")) or {}
        attachment_data = attachments.get((identity, index))
        if attachment_data is None:
            attachment_data = _binary_attachment_for_url(
                as_string(attachment.get("url")) or "", attachments
            )
        contents.append(
            DocumentContentView(
                title=as_string(attachment.get("title")) or f"Document {index + 1}",
                content_type=as_string(attachment.get("contentType")) or "",
                text=inline_attachment_text(attachment) or "",
                attachment_path=attachment_data["path"] if attachment_data else "",
                url=as_string(attachment.get("url")) or "",
            )
        )
    return DocumentReferenceView(
        title=title,
        rows=rows,
        codings=_coding_rows(resource, ("type", "category", "context.facilityType")),
        contents=contents,
    )


def build_generic_view(resource: JsonObject) -> GenericView:
    title = _resource_title(resource) or as_string(resource.get("resourceType")) or "FHIR Resource"
    rows = _rows(
        ("Status", as_string(resource.get("status"))),
        ("Date", _first_string(resource, "date", "recordedDate", "issued")),
    )
    fields: list[GenericField] = []
    for key, value in resource.items():
        if key in {"resourceType", "id", "meta", "text", "status"}:
            continue
        rendered = _generic_field(value)
        fields.append(GenericField(key, rendered, isinstance(value, (dict, list))))
    return GenericView(title=title, rows=rows, fields=fields)


def _observation_title(resource: JsonObject) -> str:
    return codeable_text(resource.get("code")) or "Observation"


def _observation_rows(
    resource: JsonObject,
    registry: dict[str, JsonObject],
    include_context: bool = True,
) -> list[Row]:
    rows = _rows(
        ("Value", _observation_value_text(resource)),
        ("Data absent reason", codeable_text(resource.get("dataAbsentReason"))),
        ("Interpretation", _join_text(_codeable_list_text(resource.get("interpretation")))),
    )
    if include_context:
        rows.extend(
            _rows(
                ("Status", as_string(resource.get("status"))),
                ("Category", _join_text(_codeable_list_text(resource.get("category")))),
                ("Effective", _effective_text(resource)),
                ("Issued", as_string(resource.get("issued"))),
                ("Performers", _reference_list_text(resource.get("performer"), registry)),
                ("Encounter", _reference_list_text(resource.get("encounter"), registry)),
                ("Method", codeable_text(resource.get("method"))),
                ("Body site", codeable_text(resource.get("bodySite"))),
                ("Specimen", _reference_list_text(resource.get("specimen"), registry)),
                ("Device", _reference_list_text(resource.get("device"), registry)),
            )
        )
    return rows


def _observation_value_text(resource: JsonObject) -> str:
    for key in (
        "valueQuantity",
        "valueCodeableConcept",
        "valueString",
        "valueBoolean",
        "valueInteger",
        "valueRange",
        "valueRatio",
        "valueSampledData",
        "valueTime",
        "valueDateTime",
        "valuePeriod",
        "valueAttachment",
    ):
        if key not in resource:
            continue
        value = resource[key]
        if key == "valueQuantity":
            return format_quantity(value)
        if key == "valueCodeableConcept":
            return codeable_text(value)
        if key == "valueRange":
            return format_range(value)
        if key == "valueRatio":
            ratio = as_dict(value) or {}
            return " / ".join(
                part
                for part in (
                    format_quantity(ratio.get("numerator")),
                    format_quantity(ratio.get("denominator")),
                )
                if part
            )
        if key == "valuePeriod":
            return format_period(value)
        if key == "valueAttachment":
            attachment = as_dict(value) or {}
            return (
                as_string(attachment.get("title")) or as_string(attachment.get("contentType")) or ""
            )
        return format_value(value)
    return ""


def _reference_ranges(value: object) -> list[RangeRow]:
    ranges: list[RangeRow] = []
    items = _dict_items(value)
    for index, reference_range in enumerate(items, start=1):
        range_type = codeable_text(reference_range.get("type"))
        text = as_string(reference_range.get("text"))
        bounds = format_range(reference_range)
        range_value = "; ".join(part for part in (text, bounds) if part)
        name = "Reference range" if len(items) == 1 else f"Reference range {index}"
        ranges.append(
            RangeRow(
                name=name,
                value=range_value,
                range_type=range_type,
                applies_to=_join_text(_codeable_list_text(reference_range.get("appliesTo"))),
                age=format_range(reference_range.get("age")),
            )
        )
    return ranges


def _reference_range_summary(value: object) -> str:
    return "; ".join(range_row.value for range_row in _reference_ranges(value) if range_row.value)


def _coding_rows(resource: JsonObject, paths: tuple[str, ...]) -> list[CodingRow]:
    rows: list[CodingRow] = []
    for path in paths:
        value: object = resource
        for part in path.split("."):
            value_dict = as_dict(value)
            if value_dict is None:
                value = None
                break
            value = value_dict.get(part)
        _append_coding_rows(rows, path, value)
    return rows


def _append_coding_rows(rows: list[CodingRow], field_name: str, value: object) -> None:
    if isinstance(value, list):
        for item in value:
            _append_coding_rows(rows, field_name, item)
        return
    concept = as_dict(value)
    if concept is None:
        return
    codings = _dict_items(concept.get("coding"))
    if not codings and as_string(concept.get("text")):
        rows.append(
            CodingRow(
                field_name=field_name,
                system="",
                code="",
                display=as_string(concept.get("text")) or "",
                version="",
            )
        )
    for coding in codings:
        rows.append(
            CodingRow(
                field_name=field_name,
                system=as_string(coding.get("system")) or "",
                code=as_string(coding.get("code")) or "",
                display=as_string(coding.get("display")) or "",
                version=as_string(coding.get("version")) or "",
            )
        )


def _notes(value: object) -> list[NoteView]:
    notes: list[NoteView] = []
    for note in _dict_items(value):
        text = as_string(note.get("text"))
        if not text:
            continue
        notes.append(
            NoteView(
                author=format_reference(note.get("authorReference"))
                or as_string(note.get("authorString"))
                or "",
                time=as_string(note.get("time")) or "",
                text=text,
            )
        )
    return notes


def _resource_title(resource: JsonObject) -> str:
    for key in ("code", "type", "vaccineCode", "medicationCodeableConcept"):
        value = resource.get(key)
        if isinstance(value, list):
            for item in value:
                title = codeable_text(item)
                if title:
                    return title
        else:
            title = codeable_text(value)
            if title:
                return title
    for key in ("name", "title", "description"):
        value = resource.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list) and value:
            first = as_dict(value[0])
            if first:
                title = format_human_name(first) or codeable_text(first)
                if title:
                    return title
    return as_string(resource.get("resourceType")) or ""


def _patient_title(resource: JsonObject) -> str:
    names = _dict_items(resource.get("name"))
    if names:
        return format_human_name(names[0]) or "Patient"
    return "Patient"


def _encounter_title(resource: JsonObject) -> str:
    for key in ("type", "serviceType", "reasonCode"):
        titles = _codeable_list_text(resource.get(key))
        if titles:
            return titles[0]
    encounter_class = as_dict(resource.get("class"))
    if encounter_class:
        display = as_string(encounter_class.get("display"))
        code = as_string(encounter_class.get("code"))
        if display or code:
            return f"{display or code} Encounter"
    return "Encounter"


def _document_title(resource: JsonObject, registry: dict[str, JsonObject]) -> str:
    document_type = codeable_text(resource.get("type")) or codeable_text(resource.get("category"))
    encounter = _first_reference(resource, ("context", "encounter"))
    encounter_resource = _resolve_reference(encounter, registry) if encounter else None
    if encounter_resource is not None:
        encounter_title = _encounter_title(encounter_resource)
        if document_type and document_type.casefold() not in encounter_title.casefold():
            return f"{encounter_title} {document_type}"
        return f"{encounter_title} Notes"
    return document_type or "Clinical Document"


def _document_date(resource: JsonObject, registry: dict[str, JsonObject]) -> str | None:
    context = as_dict(resource.get("context")) or {}
    clinical_date = _period_start(context.get("period"))
    if clinical_date:
        return clinical_date
    encounter_reference = _first_reference(resource, ("context", "encounter"))
    encounter = _resolve_reference(encounter_reference, registry) if encounter_reference else None
    if encounter is not None:
        encounter_date = _period_start(encounter.get("period"))
        if encounter_date:
            return encounter_date
    return as_string(resource.get("date"))


def _medication_title(resource: JsonObject) -> str:
    return codeable_text(resource.get("medicationCodeableConcept")) or format_reference(
        resource.get("medicationReference")
    )


def _add_observation_properties(resource: JsonObject, properties: dict[str, object]) -> None:
    interpretation = _codeable_list_text(resource.get("interpretation"))
    if interpretation:
        properties["interpretation"] = interpretation
    quantity = as_dict(resource.get("valueQuantity"))
    if quantity is not None:
        value = quantity.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            properties["value_number"] = value
        unit = as_string(quantity.get("unit")) or as_string(quantity.get("code"))
        if unit:
            properties["value_unit"] = unit
        code = as_string(quantity.get("code"))
        if code:
            properties["value_code"] = code
    elif "valueString" in resource:
        properties["value_text"] = as_string(resource.get("valueString"))


def _first_string(resource: JsonObject, *keys: str) -> str | None:
    for key in keys:
        value = as_string(resource.get(key))
        if value:
            return value
    return None


def _period_start(value: object) -> str | None:
    period = as_dict(value)
    if period is None:
        return None
    return as_string(period.get("start")) or as_string(period.get("end"))


def _effective_text(resource: JsonObject) -> str:
    if not resource:
        return ""
    for key in ("effectiveDateTime", "occurrenceDateTime"):
        value = as_string(resource.get(key))
        if value:
            return value
    for key in ("effectivePeriod", "occurrencePeriod", "performedPeriod"):
        value = format_period(resource.get(key))
        if value:
            return value
    timing = as_dict(resource.get("effectiveTiming"))
    if timing is not None:
        return format_value(timing)
    return ""


def _codeable_list_text(value: object) -> list[str]:
    return [text for item in as_list(value) if (text := codeable_text(item))]


def _reference_list_text(
    value: object,
    registry: dict[str, JsonObject] | None = None,
) -> str:
    texts: list[str] = []
    items = value if isinstance(value, list) else [value]
    for item in items:
        text = (
            _resolved_reference_text(item, registry)
            if registry is not None
            else format_reference(item)
        )
        if text:
            texts.append(text)
    return "; ".join(texts)


def _resolved_reference_text(
    value: object,
    registry: dict[str, JsonObject],
) -> str:
    reference = as_dict(value)
    if reference is not None:
        target = as_string(reference.get("reference"))
        if target:
            resource = registry.get(target)
            if resource is not None:
                title = _resource_title(resource)
                if title:
                    return title
    return format_reference(value)


def _has_category(resource: JsonObject, expected: str) -> bool:
    for category in _dict_items(resource.get("category")):
        if codeable_text(category).casefold() == expected.casefold():
            return True
        for coding in _dict_items(category.get("coding")):
            if (as_string(coding.get("code")) or "").casefold() == expected.casefold():
                return True
    return False


def _first_reference(resource: JsonObject, path: tuple[str, ...]) -> object:
    value: object = resource
    for part in path:
        value_dict = as_dict(value)
        if value_dict is None:
            return None
        value = value_dict.get(part)
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _resolve_reference(
    reference: object,
    registry: dict[str, JsonObject],
) -> JsonObject | None:
    reference_dict = as_dict(reference)
    if reference_dict is None:
        return None
    target = as_string(reference_dict.get("reference"))
    if not target:
        return None
    return registry.get(target)


def _identity(resource: JsonObject) -> str:
    resource_type = as_string(resource.get("resourceType")) or ""
    resource_id = as_string(resource.get("id")) or ""
    return f"{resource_type}/{resource_id}" if resource_type and resource_id else ""


def _dict_items(value: object) -> list[JsonObject]:
    return [item for raw in as_list(value) if (item := as_dict(raw)) is not None]


def _join_text(values: list[str]) -> str:
    return "; ".join(value for value in values if value)


def _with_suffix(title: str, suffix: str) -> str:
    if suffix.casefold() in title.casefold():
        return title
    return f"{title} {suffix}"


def _binary_attachment_for_url(
    url: str,
    attachments: dict[tuple[str, int], AttachmentData],
) -> AttachmentData | None:
    if not url:
        return None
    parts = urlsplit(url).path.rstrip("/").split("/")
    if len(parts) >= 2 and parts[-2] == "Binary":
        return attachments.get((f"Binary/{parts[-1]}", 0))
    return None


def _generic_field(value: object) -> str:
    if isinstance(value, (dict, list)):
        return json_code(value)
    if value is None:
        return "null"
    return format_value(value)


def _rows(*rows: tuple[str, str | None]) -> list[Row]:
    return [Row(label, value) for label, value in rows if value]


def _tag_component(value: str) -> str:
    return "".join(character.lower() if character.isalnum() else "-" for character in value).strip(
        "-"
    )
