from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from fhir_extractor.cli import app

FIXTURE = Path(__file__).parent / "fixtures" / "bundle.json"
runner = CliRunner()


def test_import_and_render_commands(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"

    imported = runner.invoke(
        app,
        [
            "import",
            str(FIXTURE),
            "--data-dir",
            str(data_dir),
            "--source-name",
            "Synthetic MyChart",
        ],
    )

    assert imported.exit_code == 0, imported.output
    assert "Raw export:" in imported.output
    assert "Resources: 10" in imported.output
    assert "Observation: 2" in imported.output
    assert "Markdown notes:" in imported.output
    assert (data_dir / "markdown" / "2026-12-31 A1C Hemoglobin Lab.md").is_file()

    rendered = runner.invoke(
        app,
        [
            "render",
            "--data-dir",
            str(data_dir),
            "--no-source-json",
        ],
    )

    assert rendered.exit_code == 0, rendered.output
    assert "Markdown notes:" in rendered.output
    assert "Complete FHIR resource" not in (
        data_dir / "markdown" / "2026-12-31 A1C Hemoglobin Lab.md"
    ).read_text(encoding="utf-8")


def test_import_rejects_empty_source_name(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "import",
            str(FIXTURE),
            "--data-dir",
            str(tmp_path / "data"),
            "--source-name",
            "   ",
        ],
    )

    assert result.exit_code != 0
    assert "Source name cannot be empty" in result.output


def test_render_without_exports_fails_cleanly(tmp_path: Path) -> None:
    result = runner.invoke(app, ["render", "--data-dir", str(tmp_path / "empty")])

    assert result.exit_code == 1
    assert "No exports found" in result.output
