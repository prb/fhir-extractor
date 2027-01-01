from __future__ import annotations

import json
from pathlib import Path

from fhir_extractor.storage import (
    create_export,
    find_latest_export,
    load_canonical_records,
    load_manifest,
)

FIXTURE = Path(__file__).parent / "fixtures" / "bundle.json"


def test_import_preserves_source_and_writes_canonical_ndjson(tmp_path: Path) -> None:
    result = create_export(FIXTURE, tmp_path / "data", "Synthetic MyChart")

    assert result.resource_total == 10
    assert result.resource_counts["Observation"] == 2
    assert result.export_dir.is_dir()
    assert (result.export_dir / "source" / "bundle.json").read_bytes() == FIXTURE.read_bytes()

    manifest = load_manifest(result.export_dir)
    assert manifest["source_name"] == "Synthetic MyChart"
    assert manifest["resource_total"] == 10
    assert manifest["source_files"][0]["path"] == "bundle.json"
    assert manifest["source_files"][0]["resource_count"] == 10
    assert manifest["aliases"]["urn:uuid:a1c-1"] == "Observation/a1c"
    assert "urn:uuid:encounter-1" in manifest["aliases"]
    a1c_provenance = next(
        item for item in manifest["records"] if item["resource"] == "Observation/a1c"
    )
    assert a1c_provenance["source"] == "bundle.json"
    assert a1c_provenance["source_index"] == 5
    assert a1c_provenance["aliases"] == ["urn:uuid:a1c-1"]

    observation_path = result.export_dir / "fhir" / "Observation.ndjson"
    lines = observation_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    observations = [json.loads(line) for line in lines]
    assert {item["id"] for item in observations} == {"a1c", "bp"}
    assert all("resourceType" in item for item in observations)


def test_canonical_records_round_trip_without_losing_extensions(tmp_path: Path) -> None:
    result = create_export(FIXTURE, tmp_path / "data", "Synthetic MyChart")
    records = load_canonical_records(result.export_dir)

    assert len(records) == 10
    basic = next(record for record in records if record.resource_type == "Basic")
    extension = basic.resource["extension"][0]
    assert extension["valueString"] == "Preserve this extension"


def test_import_directory_and_find_latest_export(tmp_path: Path) -> None:
    source_dir = tmp_path / "input"
    source_dir.mkdir()
    (source_dir / "bundle.json").write_bytes(FIXTURE.read_bytes())
    (source_dir / "ignore.txt").write_text("not FHIR", encoding="utf-8")

    first = create_export(source_dir, tmp_path / "data", "Synthetic MyChart")
    second = create_export(source_dir, tmp_path / "data", "Synthetic MyChart")

    assert first.export_id != second.export_id
    assert find_latest_export(tmp_path / "data") == second.export_dir
    assert any("Skipped unsupported file: ignore.txt" in warning for warning in second.warnings)


def test_bundle_operation_outcomes_are_not_clinical_records(tmp_path: Path) -> None:
    source = tmp_path / "bundle.json"
    source.write_text(
        json.dumps(
            {
                "resourceType": "Bundle",
                "type": "searchset",
                "entry": [
                    {"resource": {"resourceType": "Patient", "id": "p1"}},
                    {
                        "resource": {
                            "resourceType": "OperationOutcome",
                            "issue": [{"diagnostics": "Informational"}],
                        }
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    result = create_export(source, tmp_path / "data", "Synthetic")

    assert result.resource_counts == {"Patient": 1}
    assert "OperationOutcome" in source.read_text(encoding="utf-8")


def test_import_rejects_invalid_resource_without_writing_final_export(tmp_path: Path) -> None:
    source = tmp_path / "invalid.ndjson"
    source.write_text('{"resourceType": "", "id": "bad"}\n', encoding="utf-8")

    try:
        create_export(source, tmp_path / "data", "Synthetic MyChart")
    except ValueError as error:
        assert "resourceType" in str(error)
    else:
        raise AssertionError("Invalid resource was accepted")

    exports_dir = tmp_path / "data" / "exports"
    if exports_dir.exists():
        assert not [path for path in exports_dir.iterdir() if not path.name.startswith(".")]
