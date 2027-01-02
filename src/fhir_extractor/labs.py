"""Deterministic, lightweight lab summaries from canonical FHIR Observations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fhir_extractor.formatters import (
    as_dict,
    as_list,
    as_string,
    codeable_text,
    format_period,
    format_quantity,
    format_range,
    format_value,
    table_cell,
)
from fhir_extractor.records import JsonObject, ResourceRecord
from fhir_extractor.storage import (
    ExportManifestData,
    load_canonical_records,
    load_manifest,
)


class LabError(ValueError):
    """Raised when a lab summary cannot be generated."""


@dataclass(frozen=True, slots=True)
class LabQuery:
    start_date: date
    end_date: date
    measurements: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LabCoding:
    system: str
    code: str
    display: str


@dataclass(frozen=True, slots=True)
class LabReferenceRange:
    text: str
    low: str
    high: str
    range_type: str
    applies_to: tuple[str, ...]
    age: str


@dataclass(frozen=True, slots=True)
class LabResult:
    date: str
    effective: str | None
    issued: str | None
    date_basis: str
    source_name: str
    export_id: str
    resource_id: str
    panel: str
    measurement: str
    codes: tuple[LabCoding, ...]
    value: str
    reference_ranges: tuple[LabReferenceRange, ...]
    interpretation: tuple[str, ...]
    status: str


@dataclass(frozen=True, slots=True)
class LabSummary:
    query: LabQuery
    results: tuple[LabResult, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ExportRecord:
    export_id: str
    source_name: str
    record: ResourceRecord


def load_lab_source_records(export_dirs: list[Path]) -> list[_ExportRecord]:
    """Load Observations and reports, keeping the newest export per source/ID."""

    selected: dict[tuple[str, str, str], _ExportRecord] = {}
    manifests: list[tuple[str, str, str, ExportManifestData, Path]] = []
    for export_dir in export_dirs:
        manifest = load_manifest(export_dir)
        manifests.append(
            (
                manifest["created_at"],
                manifest["export_id"],
                str(export_dir),
                manifest,
                export_dir,
            )
        )
    for _created_at, export_id, _path_text, manifest, export_dir in sorted(
        manifests, key=lambda item: (item[0], item[1], item[2])
    ):
        for record in load_canonical_records(export_dir):
            if record.resource_type not in {"Observation", "DiagnosticReport"}:
                continue
            identity = record.identity or f"{record.resource_type}#{record.content_hash}"
            key = (manifest["source_name"], record.resource_type, identity)
            selected[key] = _ExportRecord(
                export_id=export_id,
                source_name=manifest["source_name"],
                record=record,
            )
    return [selected[key] for key in sorted(selected)]


def extract_lab_results(
    source_records: list[_ExportRecord],
    query: LabQuery,
) -> LabSummary:
    """Extract a deterministic lab summary from canonical resources."""

    if query.end_date < query.start_date:
        raise LabError("The end date must be on or after the start date.")

    panel_map = _build_panel_map(source_records)
    results: list[LabResult] = []
    warnings: list[str] = []
    for source_record in source_records:
        resource = source_record.record.resource
        if source_record.record.resource_type != "Observation":
            continue
        if query.sources and source_record.source_name not in query.sources:
            continue
        if resource.get("status") == "entered-in-error":
            continue
        if not _is_lab_observation(source_record, panel_map):
            continue
        date_info = _observation_date(resource)
        if date_info is None:
            warnings.append(
                f"{source_record.source_name} {source_record.record.identity or ''}: "
                "no usable date; skipped"
            )
            continue
        date_text, _effective, _issued, _basis = date_info
        observation_date = date.fromisoformat(date_text)
        if not query.start_date <= observation_date <= query.end_date:
            continue
        results.extend(_results_for_observation(source_record, date_info, panel_map, query))

    results.sort(key=_result_sort_key)
    return LabSummary(
        query=query,
        results=tuple(results),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def render_lab_markdown(summary: LabSummary) -> str:
    """Render a compact Markdown table without embedded FHIR JSON."""

    lines = ["# Lab Summary", ""]
    if summary.query.start_date == summary.query.end_date:
        lines.append(f"Date: {summary.query.start_date.isoformat()}")
    else:
        lines.append(
            f"Date range: {summary.query.start_date.isoformat()} to "
            f"{summary.query.end_date.isoformat()} (inclusive)"
        )
    if summary.query.measurements:
        lines.append(f"Measurements: {', '.join(summary.query.measurements)}")
    if summary.query.sources:
        lines.append(f"Sources: {', '.join(summary.query.sources)}")
    lines.append(f"Results: {len(summary.results)}")
    lines.append("")

    if not summary.results:
        lines.append("No matching lab results.")
        return "\n".join(lines) + "\n"

    include_source = len({result.source_name for result in summary.results}) > 1
    include_status = any(result.status and result.status != "final" for result in summary.results)
    headers = ["Date", "Panel", "Measurement", "Result", "Reference range", "Interpretation"]
    if include_status:
        headers.append("Status")
    if include_source:
        headers.append("Source")
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join("---" for _ in headers) + " |")

    for result in summary.results:
        date_text = result.date
        if result.date_basis == "issued":
            date_text = f"{date_text} (issued)"
        reference_range = "; ".join(item.text for item in result.reference_ranges if item.text)
        interpretation = "; ".join(result.interpretation)
        row = [
            date_text,
            result.panel or "—",
            result.measurement,
            result.value or "—",
            reference_range or "—",
            interpretation or "—",
        ]
        if include_status:
            row.append(result.status or "—")
        if include_source:
            row.append(result.source_name)
        lines.append("| " + " | ".join(table_cell(value) for value in row) + " |")
    return "\n".join(lines) + "\n"


def render_lab_jsonl(summary: LabSummary) -> str:
    """Render one structured JSON object per measurement."""

    lines: list[str] = []
    for result in summary.results:
        value = {
            "date": result.date,
            "date_basis": result.date_basis,
            "effective": result.effective,
            "issued": result.issued,
            "source": result.source_name,
            "export_id": result.export_id,
            "resource_id": result.resource_id,
            "panel": result.panel,
            "measurement": result.measurement,
            "codes": [
                {
                    "system": coding.system,
                    "code": coding.code,
                    "display": coding.display,
                }
                for coding in result.codes
            ],
            "value": result.value,
            "reference_ranges": [
                {
                    "text": item.text,
                    "low": item.low,
                    "high": item.high,
                    "type": item.range_type,
                    "applies_to": list(item.applies_to),
                    "age": item.age,
                }
                for item in result.reference_ranges
            ],
            "interpretation": list(result.interpretation),
            "status": result.status,
        }
        lines.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return "\n".join(lines) + ("\n" if lines else "")


def lab_summary_filename(query: LabQuery, extension: str) -> str:
    if query.start_date == query.end_date:
        stem = f"{query.start_date.isoformat()} Lab Summary"
    else:
        stem = f"{query.start_date.isoformat()} to {query.end_date.isoformat()} Lab Summary"
    return f"{stem}.{extension}"


def write_lab_output(path: Path, content: str, force: bool = False) -> bool:
    """Write a summary, returning False when an identical file already exists."""

    if path.exists():
        existing = path.read_text(encoding="utf-8")
        if existing == content:
            return False
        if not force:
            raise LabError(
                f"Output already exists with different content: {path}. "
                "Use --force to overwrite it."
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def _build_panel_map(
    source_records: list[_ExportRecord],
) -> dict[tuple[str, str], set[str]]:
    panel_map: dict[tuple[str, str], set[str]] = {}
    aliases: dict[tuple[str, str], str] = {}
    for source_record in source_records:
        record = source_record.record
        if record.identity:
            for alias in record.aliases:
                aliases[(source_record.source_name, alias)] = record.identity

    for source_record in source_records:
        record = source_record.record
        resource = record.resource
        if record.resource_type == "DiagnosticReport":
            if not _is_lab_report(resource):
                continue
            panel = _resource_title(resource) or "Lab panel"
            references = _reference_list(resource.get("result"))
        elif record.resource_type == "Observation":
            if resource.get("status") == "entered-in-error":
                continue
            if not _is_lab_category(resource):
                continue
            panel = _observation_name(resource)
            references = _reference_list(resource.get("hasMember"))
        else:
            continue
        for reference in references:
            identity = _normalize_reference(source_record.source_name, reference, aliases)
            if identity is not None:
                panel_map.setdefault((source_record.source_name, identity), set()).add(panel)
    return panel_map


def _results_for_observation(
    source_record: _ExportRecord,
    date_info: tuple[str, str | None, str | None, str],
    panel_map: dict[tuple[str, str], set[str]],
    query: LabQuery,
) -> list[LabResult]:
    resource = source_record.record.resource
    parent_name = _observation_name(resource)
    panel = "; ".join(
        sorted(
            panel_map.get(
                (source_record.source_name, source_record.record.identity or ""),
                set(),
            ),
            key=lambda title: (title.casefold(), title),
        )
    )
    results: list[LabResult] = []
    components = _dict_list(resource.get("component"))
    has_members = bool(as_list(resource.get("hasMember")))
    has_own_value = any(key.startswith("value") for key in resource) or (
        "dataAbsentReason" in resource
    )

    if has_own_value or (not components and not has_members):
        result = _build_result(
            source_record=source_record,
            value_source=resource,
            measurement=parent_name,
            panel=panel,
            date_info=date_info,
        )
        if _matches_measurement(result, query.measurements):
            results.append(result)

    for component in components:
        component_name = _observation_name(component)
        result = _build_result(
            source_record=source_record,
            value_source=component,
            measurement=component_name,
            panel=panel or parent_name,
            date_info=date_info,
        )
        if _matches_measurement(result, query.measurements):
            results.append(result)
    return results


def _build_result(
    source_record: _ExportRecord,
    value_source: JsonObject,
    measurement: str,
    panel: str,
    date_info: tuple[str, str | None, str | None, str],
) -> LabResult:
    resource = source_record.record.resource
    date_text, effective, issued, basis = date_info
    codes = _codings(value_source.get("code"))
    if not codes and value_source is not resource:
        codes = _codings(resource.get("code"))
    return LabResult(
        date=date_text,
        effective=effective,
        issued=issued,
        date_basis=basis,
        source_name=source_record.source_name,
        export_id=source_record.export_id,
        resource_id=source_record.record.identity or "",
        panel=panel,
        measurement=measurement,
        codes=codes,
        value=_format_lab_value(value_source),
        reference_ranges=_reference_ranges(value_source.get("referenceRange")),
        interpretation=tuple(_codeable_list_text(value_source.get("interpretation"))),
        status=as_string(resource.get("status")) or "",
    )


def _is_lab_observation(
    source_record: _ExportRecord,
    panel_map: dict[tuple[str, str], set[str]],
) -> bool:
    resource = source_record.record.resource
    if resource.get("status") == "entered-in-error":
        return False
    if _is_lab_category(resource):
        return True
    if _has_non_lab_category(resource):
        return False
    identity = source_record.record.identity
    return bool(identity and (source_record.source_name, identity) in panel_map)


def _is_lab_category(resource: JsonObject) -> bool:
    return any(_category_is_lab(category) for category in _dict_list(resource.get("category")))


def _category_is_lab(category: JsonObject) -> bool:
    for coding in _dict_list(category.get("coding")):
        code = as_string(coding.get("code")) or ""
        if code.casefold() in {"lab", "laboratory"}:
            return True
        display = as_string(coding.get("display")) or ""
        if "laboratory" in display.casefold():
            return True
    text = as_string(category.get("text")) or ""
    return text.casefold() in {"lab", "laboratory"} or "laboratory" in text.casefold()


def _has_non_lab_category(resource: JsonObject) -> bool:
    for category in _dict_list(resource.get("category")):
        if _category_is_lab(category):
            continue
        if _dict_list(category.get("coding")) or as_string(category.get("text")):
            return True
    return False


def _is_lab_report(resource: JsonObject) -> bool:
    if resource.get("status") == "entered-in-error":
        return False
    categories = _dict_list(resource.get("category"))
    if not categories:
        return True
    return any(_category_is_lab(category) for category in categories)


def _observation_date(
    resource: JsonObject,
) -> tuple[str, str | None, str | None, str] | None:
    issued = as_string(resource.get("issued"))
    for key in ("effectiveDateTime", "effectiveInstant"):
        effective = as_string(resource.get(key))
        date_text = _full_date(effective)
        if date_text is not None:
            return date_text, effective, issued, "effective"
    period = as_dict(resource.get("effectivePeriod"))
    if period is not None:
        for key in ("start", "end"):
            period_value = as_string(period.get(key))
            date_text = _full_date(period_value)
            if date_text is not None:
                return date_text, period_value, issued, "effective"
    date_text = _full_date(issued)
    if date_text is not None:
        return date_text, None, issued, "issued"
    return None


def _full_date(value: str | None) -> str | None:
    if not value or len(value) < 10:
        return None
    candidate = value[:10]
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return None
    return candidate


def _observation_name(resource: JsonObject) -> str:
    text = codeable_text(resource.get("code"))
    if text:
        return text
    return "Unknown measurement"


def _resource_title(resource: JsonObject) -> str:
    return codeable_text(resource.get("code"))


def _reference_list(value: object) -> list[str]:
    references: list[str] = []
    for item in _dict_list(value):
        reference = as_string(item.get("reference"))
        if reference:
            references.append(reference)
    return references


def _normalize_reference(
    source_name: str,
    reference: str,
    aliases: dict[tuple[str, str], str],
) -> str | None:
    alias = aliases.get((source_name, reference))
    if alias is not None:
        return alias
    if reference.startswith("#") or reference.startswith("urn:"):
        return None
    parts = urlsplit(reference).path.rstrip("/").split("/")
    if len(parts) < 2:
        return None
    resource_type, resource_id = parts[-2], parts[-1]
    if resource_type not in {"Observation", "DiagnosticReport"}:
        return None
    return f"{resource_type}/{resource_id}"


def _codings(value: object) -> tuple[LabCoding, ...]:
    concept = as_dict(value)
    if concept is None:
        return ()
    codings: list[LabCoding] = []
    for coding in _dict_list(concept.get("coding")):
        system = as_string(coding.get("system")) or ""
        code = as_string(coding.get("code")) or ""
        display = as_string(coding.get("display")) or ""
        if system or code or display:
            codings.append(LabCoding(system=system, code=code, display=display))
    return _dedupe_codings(codings)


def _dedupe_codings(
    codings: tuple[LabCoding, ...] | list[LabCoding],
) -> tuple[LabCoding, ...]:
    return tuple(dict.fromkeys(codings))


def _reference_ranges(value: object) -> tuple[LabReferenceRange, ...]:
    ranges: list[LabReferenceRange] = []
    for reference_range in _dict_list(value):
        ranges.append(
            LabReferenceRange(
                text=_compact_range_text(reference_range),
                low=format_quantity(reference_range.get("low")),
                high=format_quantity(reference_range.get("high")),
                range_type=codeable_text(reference_range.get("type")),
                applies_to=tuple(_codeable_list_text(reference_range.get("appliesTo"))),
                age=format_range(reference_range.get("age")),
            )
        )
    return tuple(ranges)


def _compact_range_text(reference_range: JsonObject) -> str:
    text = as_string(reference_range.get("text"))
    if text:
        return text
    low_value = _amount_and_unit(reference_range.get("low"))
    high_value = _amount_and_unit(reference_range.get("high"))
    if low_value and high_value:
        if not low_value[2] and not high_value[2] and low_value[1] == high_value[1]:
            unit = f" {low_value[1]}" if low_value[1] else ""
            return f"{low_value[0]}-{high_value[0]}{unit}"
        return (
            f"{format_quantity(reference_range.get('low'))}-"
            f"{format_quantity(reference_range.get('high'))}"
        )
    if low_value:
        formatted = format_quantity(reference_range.get("low"))
        return formatted if low_value[2] else f">= {formatted}"
    if high_value:
        formatted = format_quantity(reference_range.get("high"))
        return formatted if high_value[2] else f"<= {formatted}"
    return ""


def _amount_and_unit(value: object) -> tuple[str, str, str] | None:
    quantity = as_dict(value)
    if quantity is None or quantity.get("value") is None:
        return None
    amount = format_value(quantity.get("value"))
    unit = as_string(quantity.get("unit")) or as_string(quantity.get("code")) or ""
    comparator = as_string(quantity.get("comparator")) or ""
    return amount, unit, comparator


def _format_lab_value(resource: JsonObject) -> str:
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
            return codeable_text(value) or format_value(value)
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
        if key == "valueSampledData":
            return "Sampled data"
        if key == "valuePeriod":
            return format_period(value)
        if key == "valueAttachment":
            attachment = as_dict(value) or {}
            return (
                as_string(attachment.get("title"))
                or as_string(attachment.get("contentType"))
                or "Attachment"
            )
        return format_value(value)
    return codeable_text(resource.get("dataAbsentReason"))


def _matches_measurement(result: LabResult, selectors: tuple[str, ...]) -> bool:
    if not selectors:
        return True
    for selector in selectors:
        if "|" in selector:
            system, code = selector.split("|", 1)
            if any(coding.system == system and coding.code == code for coding in result.codes):
                return True
        elif re.fullmatch(r"\d+-\d+", selector):
            if any(coding.code == selector for coding in result.codes):
                return True
        else:
            folded = selector.casefold()
            if result.measurement.casefold() == folded or any(
                coding.display.casefold() == folded for coding in result.codes if coding.display
            ):
                return True
    return False


def _result_sort_key(result: LabResult) -> tuple[str, str, str, str, str, str, int]:
    return (
        result.date,
        result.source_name.casefold(),
        result.panel.casefold(),
        result.measurement.casefold(),
        result.resource_id,
        result.export_id,
        -1 if result.date_basis == "effective" else 0,
    )


def _codeable_list_text(value: object) -> list[str]:
    return [text for item in as_list(value) if (text := codeable_text(item))]


def _dict_list(value: object) -> list[JsonObject]:
    return [item for raw in as_list(value) if (item := as_dict(raw)) is not None]
