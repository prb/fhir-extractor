"""Local configuration for Epic application credentials."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast


class ConfigError(ValueError):
    """Raised when local application configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class EpicAppConfig:
    client_id: str
    non_production_client_id: str


@dataclass(frozen=True, slots=True)
class OrganizationConfig:
    key: str
    name: str
    fhir_base_url: str


def load_organizations(path: Path) -> dict[str, OrganizationConfig]:
    """Load public organization R4 endpoints from TOML."""

    if not path.is_file():
        raise ConfigError(f"Organization config not found: {path}")
    try:
        with path.open("rb") as handle:
            value = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Could not read organization config: {path}") from error

    raw_organizations = value.get("organizations")
    if not isinstance(raw_organizations, dict):
        raise ConfigError(f"Missing [organizations] table in: {path}")
    organizations: dict[str, OrganizationConfig] = {}
    for key, raw_organization in raw_organizations.items():
        if not isinstance(key, str) or not isinstance(raw_organization, dict):
            continue
        organization = cast(dict[str, Any], raw_organization)
        name = organization.get("name")
        base_url = organization.get("fhir_base_url")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"Missing organization name for {key!r} in: {path}")
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise ConfigError(f"Organization {key!r} must use an HTTPS R4 base URL")
        organizations[key] = OrganizationConfig(
            key=key,
            name=name.strip(),
            fhir_base_url=base_url.strip(),
        )
    if not organizations:
        raise ConfigError(f"No organizations configured in: {path}")
    return dict(sorted(organizations.items()))


def load_epic_app_config(path: Path) -> EpicAppConfig:
    """Load client IDs from gitignored local configuration."""

    if not path.is_file():
        raise ConfigError(
            f"Local config not found: {path}. "
            "Copy config/local.example.toml to data/config.toml and add your client IDs."
        )
    try:
        with path.open("rb") as handle:
            value = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Could not read local config: {path}") from error

    epic = value.get("epic")
    if not isinstance(epic, dict):
        raise ConfigError(f"Missing [epic] table in local config: {path}")
    epic_table = cast(dict[str, Any], epic)
    client_id = _required_string(epic_table, "client_id", path)
    non_production_client_id = _required_string(epic_table, "non_production_client_id", path)
    return EpicAppConfig(
        client_id=client_id,
        non_production_client_id=non_production_client_id,
    )


def _required_string(table: dict[str, Any], key: str, path: Path) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Missing or empty epic.{key} in local config: {path}")
    if value.startswith("YOUR_"):
        raise ConfigError(f"Replace the placeholder epic.{key} in local config: {path}")
    return value.strip()
