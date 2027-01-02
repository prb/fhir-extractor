from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from fhir_extractor.cli import app
from fhir_extractor.labs import (
    LabError,
    LabQuery,
    LabResult,
    LabSummary,
    _compact_range_text,
    _ExportRecord,
    extract_lab_results,
    lab_summary_filename,
    load_lab_source_records,
    render_lab_jsonl,
    render_lab_markdown,
    write_lab_output,
)
from fhir_extractor.storage import create_export, list_exports

FIXTURE = Path(__file__).parent / "fixtures" / "labs_bundle.json"
EDGE_FIXTURE = Path(__file__).parent / "fixtures" / "labs_edge_cases.json"
runner = CliRunner()


def _export(tmp_path: Path, source_name: str = "Synthetic Lab") -> Path:
    return create_export(FIXTURE, tmp_path / "data", source_name).export_dir


def _edge_export(tmp_path: Path) -> Path:
    return create_export(EDGE_FIXTURE, tmp_path / "data", "Edge Lab").export_dir


def _query(start: str = "2026-12-06", end: str = "2026-12-31") -> LabQuery:
    return LabQuery(start_date=date.fromisoformat(start), end_date=date.fromisoformat(end))


def test_load_lab_source_records_deduplicates_repeated_exports(tmp_path: Path) -> None:
    _export(tmp_path)
    _export(tmp_path)

    records = load_lab_source_records(list_exports(tmp_path / "data"))

    assert len(list_exports(tmp_path / "data")) == 2
    assert len(records) == 13


def test_extract_lab_results_filters_vitals_and_dates(tmp_path: Path) -> None:
    _export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    summary = extract_lab_results(records, _query(end="2026-12-06"))

    assert [result.measurement for result in summary.results] == ["Hemoglobin", "WBC"]
    assert all(result.panel == "CBC with Differential" for result in summary.results)
    wbc = next(result for result in summary.results if result.measurement == "WBC")
    assert wbc.value == "10.09 10*3/uL"
    assert wbc.reference_ranges[0].text == "4.3-10.0 10*3/uL"
    assert wbc.interpretation == ("High",)
    assert wbc.date_basis == "effective"
    assert wbc.resource_id == "Observation/wbc"
    hemoglobin = next(result for result in summary.results if result.measurement == "Hemoglobin")
    assert hemoglobin.reference_ranges[0].text == "13.0-18.0 g/dL"
    assert hemoglobin.interpretation == ()


def test_extract_lab_results_expands_components(tmp_path: Path) -> None:
    _export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    summary = extract_lab_results(records, _query(start="2026-12-31"))

    measurements = [result.measurement for result in summary.results]
    assert measurements == [
        "Hemoglobin A1C",
        "Potassium",
        "Sodium",
        "HIV-1/2",
        "HDL Cholesterol",
        "LDL Cholesterol",
    ]
    assert all(result.measurement != "Electrolyte Panel" for result in summary.results)
    sodium = next(result for result in summary.results if result.measurement == "Sodium")
    assert sodium.panel == "Electrolyte Panel"
    assert sodium.value == "140 mmol/L"
    assert sodium.reference_ranges[0].text == "136-145"
    potassium = next(result for result in summary.results if result.measurement == "Potassium")
    assert potassium.reference_ranges[0].text == "3.5-5.1 mmol/L"
    hiv = next(result for result in summary.results if result.measurement == "HIV-1/2")
    assert hiv.value == "Nonreactive"
    assert hiv.reference_ranges == ()


def test_measurement_filters_accept_codes_and_names(tmp_path: Path) -> None:
    _export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    by_loinc = extract_lab_results(
        records, LabQuery(date(2026, 12, 6), date(2026, 12, 31), ("6690-2",))
    )
    by_name = extract_lab_results(
        records, LabQuery(date(2026, 12, 6), date(2026, 12, 31), ("Sodium",))
    )
    by_system_code = extract_lab_results(
        records,
        LabQuery(
            date(2026, 12, 6),
            date(2026, 12, 31),
            ("http://loinc.org|4548-4",),
        ),
    )

    assert [result.measurement for result in by_loinc.results] == ["WBC"]
    assert [result.measurement for result in by_name.results] == ["Sodium"]
    assert [result.measurement for result in by_system_code.results] == ["Hemoglobin A1C"]


def test_multiple_sources_are_separate_and_render_source_column(tmp_path: Path) -> None:
    _export(tmp_path, "Org A")
    _export(tmp_path, "Org B")
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    summary = extract_lab_results(records, LabQuery(date(2026, 12, 31), date(2026, 12, 31)))
    markdown = render_lab_markdown(summary)

    assert len(summary.results) == 12
    assert {result.source_name for result in summary.results} == {"Org A", "Org B"}
    assert (
        "| Date | Panel | Measurement | Result | Reference range | Interpretation | Source |"
        in markdown
    )

    filtered = extract_lab_results(
        records,
        LabQuery(
            date(2026, 12, 31),
            date(2026, 12, 31),
            sources=("Org A",),
        ),
    )
    assert len(filtered.results) == 6
    assert {result.source_name for result in filtered.results} == {"Org A"}


def test_render_markdown_is_compact_and_complete(tmp_path: Path) -> None:
    _export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))
    summary = extract_lab_results(records, _query(end="2026-12-06"))

    markdown = render_lab_markdown(summary)

    assert markdown.startswith("# Lab Summary\n\nDate: 2026-12-06\nResults: 2\n")
    assert "| Date | Panel | Measurement | Result | Reference range | Interpretation |" in markdown
    assert "Source |" not in markdown
    assert "10.09 10*3/uL" in markdown
    assert "4.3-10.0 10*3/uL" in markdown
    assert "High" in markdown
    assert "Heart rate" not in markdown
    assert "http://loinc.org" not in markdown
    assert "Complete FHIR resource" not in markdown


def test_render_jsonl_has_structured_fields(tmp_path: Path) -> None:
    _export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))
    summary = extract_lab_results(records, _query(end="2026-12-06"))

    lines = render_lab_jsonl(summary).splitlines()
    first = json.loads(lines[0])

    assert len(lines) == 2
    assert first["date"] == "2026-12-06"
    assert first["panel"] == "CBC with Differential"
    assert first["measurement"] == "Hemoglobin"
    assert first["codes"] == [
        {"system": "http://loinc.org", "code": "718-7", "display": "Hemoglobin"}
    ]
    assert first["reference_ranges"][0]["low"] == "13.0 g/dL"
    assert first["reference_ranges"][0]["high"] == "18.0 g/dL"
    assert first["interpretation"] == []


def test_write_lab_output_is_idempotent_and_protects_edits(tmp_path: Path) -> None:
    output = tmp_path / "labs" / "summary.md"

    assert write_lab_output(output, "first")
    assert not write_lab_output(output, "first")
    assert output.read_text(encoding="utf-8") == "first"

    output.write_text("edited", encoding="utf-8")
    with pytest.raises(LabError, match="Use --force"):
        write_lab_output(output, "second")
    assert write_lab_output(output, "second", force=True)
    assert output.read_text(encoding="utf-8") == "second"


def test_labs_cli_writes_markdown_and_jsonl(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _export(tmp_path)

    markdown = runner.invoke(
        app,
        [
            "labs",
            "--from",
            "2026-12-06",
            "--to",
            "2026-12-31",
            "--data-dir",
            str(data_dir),
            "--output-dir",
            str(tmp_path / "labs"),
        ],
    )
    jsonl = runner.invoke(
        app,
        [
            "labs",
            "--from",
            "2026-12-06",
            "--to",
            "2026-12-31",
            "--data-dir",
            str(data_dir),
            "--output-dir",
            str(tmp_path / "labs"),
            "--format",
            "jsonl",
        ],
    )

    assert markdown.exit_code == 0, markdown.output
    assert jsonl.exit_code == 0, jsonl.output
    assert "Lab results: 8" in markdown.output
    markdown_path = tmp_path / "labs" / "2026-12-06 to 2026-12-31 Lab Summary.md"
    jsonl_path = tmp_path / "labs" / "2026-12-06 to 2026-12-31 Lab Summary.jsonl"
    assert markdown_path.is_file()
    assert jsonl_path.is_file()
    assert len(jsonl_path.read_text(encoding="utf-8").splitlines()) == 8


def test_labs_cli_rejects_invalid_dates(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "labs",
            "--from",
            "2026-02-30",
            "--to",
            "2026-12-31",
            "--data-dir",
            str(tmp_path),
        ],
    )

    assert result.exit_code != 0
    assert "Use YYYY-MM-DD" in result.output


def test_non_lab_and_entered_reports_do_not_promote_observations(
    tmp_path: Path,
) -> None:
    _edge_export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    summary = extract_lab_results(records, LabQuery(date(2026, 12, 31), date(2026, 12, 31)))

    measurements = {result.measurement for result in summary.results}
    assert measurements == {
        "Uncategorized Lab",
        "Sodium",
        "Potassium",
        "Member A",
        "Prelim Lab",
        "Issued Only Lab",
        "Instant Lab",
    }
    assert "Heart rate" not in measurements
    assert "Respiratory rate" not in measurements
    assert "Entered Error Lab" not in measurements
    assert "Entered Report Lab" not in measurements
    assert summary.warnings == ()
    uncategorized = next(
        result for result in summary.results if result.measurement == "Uncategorized Lab"
    )
    assert uncategorized.panel == "Uncategorized Panel"
    member = next(result for result in summary.results if result.measurement == "Member A")
    assert member.panel == "Member Panel"


def test_component_codes_do_not_include_parent_panel_code(tmp_path: Path) -> None:
    _edge_export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))

    summary = extract_lab_results(records, LabQuery(date(2026, 12, 31), date(2026, 12, 31)))
    sodium = next(result for result in summary.results if result.measurement == "Sodium")
    assert [coding.code for coding in sodium.codes] == ["2951-2"]

    parent_filtered = extract_lab_results(
        records,
        LabQuery(date(2026, 12, 31), date(2026, 12, 31), ("24326-1",)),
    )
    assert parent_filtered.results == ()


def test_non_final_status_and_issued_date_render(tmp_path: Path) -> None:
    _edge_export(tmp_path)
    records = load_lab_source_records(list_exports(tmp_path / "data"))
    summary = extract_lab_results(records, LabQuery(date(2026, 12, 31), date(2026, 12, 31)))

    markdown = render_lab_markdown(summary)
    issued = next(result for result in summary.results if result.measurement == "Issued Only Lab")
    instant = next(result for result in summary.results if result.measurement == "Instant Lab")

    assert issued.date_basis == "issued"
    assert instant.date_basis == "effective"
    assert "| Status |" in markdown
    assert "preliminary" in markdown
    assert "2026-12-31 (issued)" in markdown


def test_compact_range_text_preserves_source_comparators() -> None:
    assert _compact_range_text({"high": {"comparator": "<", "value": 5.7, "unit": "%"}}) == "<5.7 %"
    assert (
        _compact_range_text({"low": {"comparator": ">", "value": 40, "unit": "mg/dL"}})
        == ">40 mg/dL"
    )
    assert _compact_range_text({"low": {"value": 40, "unit": "mg/dL"}}) == ">= 40 mg/dL"


def test_default_output_directory_follows_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _export(tmp_path)

    result = runner.invoke(
        app,
        [
            "labs",
            "--from",
            "2026-12-06",
            "--to",
            "2026-12-06",
            "--data-dir",
            str(data_dir),
        ],
    )

    expected = data_dir / "labs" / "2026-12-06 Lab Summary.md"
    assert result.exit_code == 0, result.output
    assert expected.is_file()
    assert str(expected) in result.output


def test_load_lab_source_records_prefers_newest_created_at(tmp_path: Path) -> None:
    first = create_export(FIXTURE, tmp_path / "a", "Synthetic Lab")
    second = create_export(FIXTURE, tmp_path / "b", "Synthetic Lab")
    first_manifest_path = first.export_dir / "manifest.json"
    second_manifest_path = second.export_dir / "manifest.json"
    first_manifest = json.loads(first_manifest_path.read_text(encoding="utf-8"))
    second_manifest = json.loads(second_manifest_path.read_text(encoding="utf-8"))
    first_manifest["created_at"] = "2027-01-02T00:00:00Z"
    second_manifest["created_at"] = "2027-01-01T00:00:00Z"
    first_manifest_path.write_text(json.dumps(first_manifest), encoding="utf-8")
    second_manifest_path.write_text(json.dumps(second_manifest), encoding="utf-8")

    records = load_lab_source_records([first.export_dir, second.export_dir])

    assert {record.export_id for record in records} == {first_manifest["export_id"]}


@pytest.fixture(scope="module")
def lab_records(tmp_path_factory: pytest.TempPathFactory) -> list[_ExportRecord]:
    tmp_path = tmp_path_factory.mktemp("lab-property")
    create_export(FIXTURE, tmp_path / "data", "Synthetic Lab")
    return load_lab_source_records(list_exports(tmp_path / "data"))


@given(
    start=st.dates(min_value=date(2026, 12, 1), max_value=date(2026, 12, 31)),
    end=st.dates(min_value=date(2026, 12, 1), max_value=date(2026, 12, 31)),
)
def test_lab_extraction_is_deterministic_and_inclusive(
    lab_records: list[_ExportRecord], start: date, end: date
) -> None:
    if end < start:
        start, end = end, start
    query = LabQuery(start, end)

    first = extract_lab_results(lab_records, query)
    second = extract_lab_results(list(reversed(lab_records)), query)

    assert first.results == second.results
    assert render_lab_markdown(first) == render_lab_markdown(second)
    assert render_lab_jsonl(first) == render_lab_jsonl(second)
    if start <= date(2026, 12, 6) <= end:
        assert any(result.date == "2026-12-06" for result in first.results)
    if start <= date(2026, 12, 31) <= end:
        assert any(result.date == "2026-12-31" for result in first.results)


@given(value=st.text(max_size=80))
def test_lab_markdown_is_safe_for_arbitrary_values(value: str) -> None:
    result = LabResult(
        date="2026-12-31",
        effective=None,
        issued=None,
        date_basis="effective",
        source_name="Org",
        export_id="export",
        resource_id="Observation/example",
        panel=value,
        measurement=value,
        codes=(),
        value=value,
        reference_ranges=(),
        interpretation=(value,),
        status="final",
    )
    summary = LabSummary(LabQuery(date(2026, 12, 31), date(2026, 12, 31)), (result,), ())

    output = render_lab_markdown(summary)

    assert all(ord(character) >= 32 or character in "\n\r\t" for character in output)


def test_lab_summary_filename() -> None:
    assert lab_summary_filename(_query(end="2026-12-06"), "md") == "2026-12-06 Lab Summary.md"
    assert lab_summary_filename(_query(), "jsonl") == "2026-12-06 to 2026-12-31 Lab Summary.jsonl"
