from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

from fhir_extractor.render import RENDER_MANIFEST_NAME, render_export
from fhir_extractor.storage import create_export

FIXTURE = Path(__file__).parent / "fixtures" / "bundle.json"


def _export(tmp_path: Path) -> Path:
    return create_export(FIXTURE, tmp_path / "data", "Synthetic MyChart").export_dir


def _frontmatter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    frontmatter, body = text.removeprefix("---\n").split("\n---\n", 1)
    assert body
    value = yaml.safe_load(frontmatter)
    assert isinstance(value, dict)
    return value


def test_render_generates_flat_obsidian_notes(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"

    result = render_export(export_dir, output_dir)

    assert "2026-12-31 A1C Hemoglobin Lab.md" in result.markdown_files
    assert "2026-12-30 Blood Pressure.md" in result.markdown_files
    assert "2026-12-17 Primary Care Visit.md" in result.markdown_files
    assert "2026-12-17 Primary Care Visit Notes.md" in result.markdown_files
    assert "2026-12-31 A1C Hemoglobin Lab Report.md" in result.markdown_files
    assert all("/" not in filename for filename in result.markdown_files)

    a1c = (output_dir / "2026-12-31 A1C Hemoglobin Lab.md").read_text(encoding="utf-8")
    assert "5.4 %" in a1c
    assert "Low: 4.0 %" in a1c
    assert "High: 5.6 %" in a1c
    assert "| Reference range | Low: 4.0 %; High: 5.6 % | Normal Range |  |  |" in a1c
    assert "# A1C Hemoglobin Lab\n\n## Observation\n\n| Field" in a1c
    assert "| Encounter | Primary Care Visit |" in a1c
    assert "Normal" in a1c
    assert "4548-4" in a1c
    assert "http://loinc.org" in a1c
    assert "Synthetic note for renderer testing." in a1c
    assert "<summary>Machine-readable source JSON</summary>" in a1c
    assert "Complete FHIR resource" in a1c

    properties = _frontmatter(output_dir / "2026-12-31 A1C Hemoglobin Lab.md")
    assert properties["title"] == "A1C Hemoglobin Lab"
    assert properties["resource_type"] == "Observation"
    assert properties["resource_id"] == "a1c"
    assert properties["source"] == "Synthetic MyChart"
    assert properties["value_number"] == 5.4
    assert properties["value_unit"] == "%"
    tags = properties["tags"]
    assert isinstance(tags, list)
    assert "health/lab" in tags
    codes = properties["codes"]
    assert isinstance(codes, list)
    assert "http://loinc.org|4548-4" in codes


def test_render_components_and_report_links(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"
    render_export(export_dir, output_dir)

    blood_pressure = (output_dir / "2026-12-30 Blood Pressure.md").read_text(encoding="utf-8")
    assert "Systolic" in blood_pressure
    assert "118 mmHg" in blood_pressure
    assert "Diastolic" in blood_pressure
    assert "76 mmHg" in blood_pressure
    assert "Below 120 mmHg" in blood_pressure
    assert "| Reference range | Below 120 mmHg; High: 120 mmHg |  |  |  |" in blood_pressure

    report = (output_dir / "2026-12-31 A1C Hemoglobin Lab Report.md").read_text(encoding="utf-8")
    assert "[[2026-12-31 A1C Hemoglobin Lab|A1C Hemoglobin Lab]]" in report
    assert "Synthetic report conclusion." in report


def test_render_decodes_inline_document_content(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"
    render_export(export_dir, output_dir)

    document = (output_dir / "2026-12-17 Primary Care Visit Notes.md").read_text(encoding="utf-8")
    assert "Synthetic visit note." in document
    assert "Assessment: stable." in document
    assert "text/plain" in document
    assert "Open the original attachment" in document
    assert "[[2026-12-17 Primary Care Visit|Primary Care Visit]]" in document


def test_generic_renderer_preserves_unknown_fields_and_extensions(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"
    render_export(export_dir, output_dir)

    basic = (output_dir / "Undated Synthetic Administrative Note.md").read_text(encoding="utf-8")
    assert "Preserve this extension" in basic
    assert "https://example.test/fhir/StructureDefinition/synthetic-extension" in basic
    assert "2026-12-18" in basic


def test_rerender_is_deterministic_and_can_omit_source_json(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"
    first = render_export(export_dir, output_dir)
    first_bytes = {
        filename: (output_dir / filename).read_bytes() for filename in first.markdown_files
    }

    second = render_export(export_dir, output_dir, include_source_json=False)
    second_bytes = {
        filename: (output_dir / filename).read_bytes() for filename in second.markdown_files
    }
    for filename, contents in first_bytes.items():
        assert (output_dir / filename).read_bytes() != contents
    a1c = (output_dir / "2026-12-31 A1C Hemoglobin Lab.md").read_text(encoding="utf-8")
    assert "Complete FHIR resource" not in a1c
    assert second.markdown_files == first.markdown_files

    third = render_export(export_dir, output_dir, include_source_json=False)
    for filename in third.markdown_files:
        assert (output_dir / filename).read_bytes() == second_bytes[filename]


def test_render_preserves_other_sources_and_suffixes_collisions(tmp_path: Path) -> None:
    first_export = create_export(FIXTURE, tmp_path / "data-a", "Org A").export_dir
    second_export = create_export(FIXTURE, tmp_path / "data-b", "Org B").export_dir
    output_dir = tmp_path / "vault"

    render_export(first_export, output_dir)
    render_export(second_export, output_dir)

    first_note = output_dir / "2026-12-31 A1C Hemoglobin Lab.md"
    second_note = output_dir / "2026-12-31 A1C Hemoglobin Lab (Org B).md"
    assert first_note.is_file()
    assert second_note.is_file()

    manifest = json.loads((output_dir / RENDER_MANIFEST_NAME).read_text(encoding="utf-8"))
    sources = {entry["source_name"] for entry in manifest["files"].values()}
    assert sources == {"Org A", "Org B"}
    attachment_entries = {
        path: entry for path, entry in manifest["files"].items() if path.startswith("_attachments/")
    }
    assert {entry["source_name"] for entry in attachment_entries.values()} == {
        "Org A",
        "Org B",
    }
    assert all((output_dir / path).is_file() for path in attachment_entries)

    render_export(first_export, output_dir)

    assert first_note.is_file()
    assert second_note.is_file()
    manifest = json.loads((output_dir / RENDER_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert any(entry["source_name"] == "Org B" for entry in manifest["files"].values())

    stale_path = output_dir / "stale-org-a.md"
    stale_path.write_text("generated", encoding="utf-8")
    manifest["files"]["stale-org-a.md"] = {
        "sha256": hashlib.sha256(b"generated").hexdigest(),
        "size_bytes": 9,
        "export_id": "older-export",
        "source_name": "Org A",
    }
    (output_dir / RENDER_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")

    render_export(first_export, output_dir)

    assert not stale_path.exists()
    assert second_note.is_file()
    assert all((output_dir / path).is_file() for path in attachment_entries)


def test_render_preserves_files_from_legacy_manifest(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "vault"
    output_dir.mkdir()
    legacy_file = output_dir / "legacy.md"
    legacy_file.write_text("legacy", encoding="utf-8")
    legacy_manifest = {
        "schema_version": 1,
        "export_id": "legacy-export",
        "rendered_at": "",
        "include_source_json": True,
        "files": {
            "legacy.md": {
                "sha256": hashlib.sha256(b"legacy").hexdigest(),
                "size_bytes": 6,
            }
        },
        "warnings": [],
    }
    (output_dir / RENDER_MANIFEST_NAME).write_text(json.dumps(legacy_manifest), encoding="utf-8")

    render_export(export_dir, output_dir)
    render_export(export_dir, output_dir)

    assert legacy_file.read_text(encoding="utf-8") == "legacy"
    manifest = json.loads((output_dir / RENDER_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    assert manifest["files"]["legacy.md"]["source_name"] is None


def test_render_removes_only_unmodified_managed_stale_files(tmp_path: Path) -> None:
    export_dir = _export(tmp_path)
    output_dir = tmp_path / "data" / "markdown"
    render_export(export_dir, output_dir)

    manifest_path = output_dir / RENDER_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    stale_path = output_dir / "stale.md"
    stale_path.write_text("generated", encoding="utf-8")
    manifest["files"]["stale.md"] = {
        "sha256": hashlib.sha256(b"generated").hexdigest(),
        "size_bytes": 9,
        "source_name": "Synthetic MyChart",
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    render_export(export_dir, output_dir)
    assert not stale_path.exists()

    stale_path.write_text("edited by user", encoding="utf-8")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["stale.md"] = {
        "sha256": hashlib.sha256(b"generated").hexdigest(),
        "size_bytes": 9,
        "source_name": "Synthetic MyChart",
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = render_export(export_dir, output_dir)
    assert stale_path.read_text(encoding="utf-8") == "edited by user"
    assert any("Kept modified stale file: stale.md" in warning for warning in result.warnings)
