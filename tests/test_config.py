from __future__ import annotations

from pathlib import Path

import pytest

from fhir_extractor.config import ConfigError, load_epic_app_config


def test_load_epic_app_config(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[epic]\nclient_id = "production"\nnon_production_client_id = "sandbox"\n',
        encoding="utf-8",
    )

    config = load_epic_app_config(path)

    assert config.client_id == "production"
    assert config.non_production_client_id == "sandbox"


def test_load_epic_app_config_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Local config not found"):
        load_epic_app_config(tmp_path / "missing.toml")


def test_load_epic_app_config_rejects_placeholders(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[epic]\nclient_id = "YOUR_PRODUCTION_CLIENT_ID"\n'
        'non_production_client_id = "YOUR_NON_PRODUCTION_CLIENT_ID"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="placeholder"):
        load_epic_app_config(path)
