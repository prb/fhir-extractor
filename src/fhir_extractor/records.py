"""Read, validate, and normalize FHIR JSON inputs."""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

JsonObject = dict[str, Any]


class RecordError(ValueError):
    """Raised when an input does not contain valid FHIR JSON resources."""


@dataclass(frozen=True, slots=True)
class SourceInput:
    """A source file and its path relative to the import root."""

    path: Path
    archive_name: str

    @property
    def is_gzip(self) -> bool:
        return self.path.name.endswith(".gz")

    @property
    def is_ndjson(self) -> bool:
        name = self.path.name.removesuffix(".gz")
        return name.endswith((".ndjson", ".jsonl"))

    @property
    def is_supported(self) -> bool:
        name = self.path.name.removesuffix(".gz")
        return self.is_ndjson or name.endswith(".json")


@dataclass(frozen=True, slots=True)
class ResourceRecord:
    """A FHIR resource plus enough provenance to identify its source."""

    resource: JsonObject
    source_name: str
    source_index: int
    aliases: tuple[str, ...] = ()

    @property
    def resource_type(self) -> str:
        return cast(str, self.resource["resourceType"])

    @property
    def resource_id(self) -> str | None:
        value = self.resource.get("id")
        return value if isinstance(value, str) else None

    @property
    def identity(self) -> str | None:
        resource_id = self.resource_id
        if resource_id is None:
            return None
        return f"{self.resource_type}/{resource_id}"

    @property
    def last_updated(self) -> str | None:
        meta = self.resource.get("meta")
        if not isinstance(meta, dict):
            return None
        value = meta.get("lastUpdated")
        return value if isinstance(value, str) else None

    def canonical_json(self) -> str:
        return canonical_json(self.resource)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()


@dataclass(slots=True)
class ImportBatch:
    """Normalized resources and non-fatal issues found while reading inputs."""

    records: list[ResourceRecord] = field(default_factory=list)
    source_inputs: list[SourceInput] = field(default_factory=list)
    source_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)


def canonical_json(value: JsonObject) -> str:
    """Serialize a resource deterministically without changing its values."""

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def collect_source_inputs(source: Path) -> tuple[list[SourceInput], list[str]]:
    """Collect supported regular files below a file or directory input."""

    if not source.exists():
        raise RecordError(f"Source does not exist: {source}")

    if source.is_file():
        source_input = SourceInput(source, source.name)
        if not source_input.is_supported:
            raise RecordError(f"Unsupported input format: {source.name}")
        return [source_input], []

    if not source.is_dir():
        raise RecordError(f"Source is neither a file nor a directory: {source}")

    inputs: list[SourceInput] = []
    warnings: list[str] = []
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            warnings.append(f"Skipped symbolic link: {_relative_name(path, source)}")
            continue
        if not path.is_file():
            continue
        source_input = SourceInput(path, str(path.relative_to(source)))
        if source_input.is_supported:
            inputs.append(source_input)
        else:
            warnings.append(f"Skipped unsupported file: {source_input.archive_name}")

    if not inputs:
        raise RecordError(f"No FHIR JSON or NDJSON files found in: {source}")
    return inputs, warnings


def read_source_resources(source_input: SourceInput) -> list[tuple[int, JsonObject, str | None]]:
    """Read resources as (index, resource, optional Bundle fullUrl) tuples."""

    if source_input.is_ndjson:
        return _read_ndjson(source_input)
    return _read_json_document(source_input)


def normalize_records(
    source_inputs: list[SourceInput],
) -> ImportBatch:
    """Read inputs, flatten Bundles, and deduplicate exact or superseded resources."""

    batch = ImportBatch(source_inputs=source_inputs)
    selected: dict[str, ResourceRecord] = {}
    anonymous: list[ResourceRecord] = []

    for source_input in source_inputs:
        try:
            entries = read_source_resources(source_input)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise RecordError(f"Could not read {source_input.archive_name}: {error}") from error

        batch.source_counts.pop(source_input.archive_name, None)
        for source_index, raw_resource, full_url in entries:
            for resource, alias, entry_index in _flatten_resource(
                raw_resource, full_url, source_index
            ):
                _validate_resource(resource, source_input.archive_name, entry_index)
                record = ResourceRecord(
                    resource=resource,
                    source_name=source_input.archive_name,
                    source_index=entry_index,
                    aliases=(alias,) if alias else (),
                )
                batch.source_counts[source_input.archive_name] = (
                    batch.source_counts.get(source_input.archive_name, 0) + 1
                )
                if alias and record.identity:
                    batch.aliases[alias] = record.identity

                identity = record.identity
                if identity is None:
                    anonymous.append(record)
                    continue

                previous = selected.get(identity)
                if previous is None:
                    selected[identity] = record
                    continue
                if previous.content_hash == record.content_hash:
                    continue

                chosen, discarded = _select_newer(previous, record)
                if chosen is None:
                    anonymous.append(record)
                    batch.warnings.append(
                        f"{identity} has conflicting versions without a clear update order; "
                        "kept both in the canonical export"
                    )
                else:
                    selected[identity] = chosen
                    batch.warnings.append(
                        f"{identity} appears multiple times with different content; "
                        f"kept {chosen.source_name}#{chosen.source_index} because it is newer "
                        f"than {discarded.source_name}#{discarded.source_index}"
                    )

    batch.records = [*selected.values(), *anonymous]
    batch.records.sort(key=_record_sort_key)
    return batch


def _read_ndjson(source_input: SourceInput) -> list[tuple[int, JsonObject, str | None]]:
    entries: list[tuple[int, JsonObject, str | None]] = []
    with _open_text(source_input) as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                raise RecordError(
                    f"Invalid NDJSON in {source_input.archive_name} at line {line_number}: "
                    f"{error.msg}"
                ) from error
            if not isinstance(value, dict):
                raise RecordError(
                    f"Expected a JSON object in {source_input.archive_name} at line {line_number}"
                )
            entries.append((line_number, cast(JsonObject, value), None))
    return entries


def _read_json_document(source_input: SourceInput) -> list[tuple[int, JsonObject, str | None]]:
    with _open_text(source_input) as handle:
        value = json.load(handle)
    if isinstance(value, list):
        entries: list[tuple[int, JsonObject, str | None]] = []
        for index, item in enumerate(value, start=1):
            if not isinstance(item, dict):
                raise RecordError(
                    f"Expected an object at index {index} in {source_input.archive_name}"
                )
            entries.append((index, cast(JsonObject, item), None))
        return entries
    if not isinstance(value, dict):
        raise RecordError(f"Expected a JSON object in {source_input.archive_name}")
    return [(1, cast(JsonObject, value), None)]


class _TextContext:
    def __init__(self, source_input: SourceInput) -> None:
        self.source_input = source_input
        self._handle: Any = None

    def __enter__(self) -> Any:
        if self.source_input.is_gzip:
            self._handle = gzip.open(self.source_input.path, mode="rt", encoding="utf-8-sig")
        else:
            self._handle = self.source_input.path.open(encoding="utf-8-sig")
        return self._handle

    def __exit__(self, *args: object) -> None:
        if self._handle is not None:
            self._handle.close()


def _open_text(source_input: SourceInput) -> _TextContext:
    return _TextContext(source_input)


def _flatten_resource(
    resource: JsonObject,
    full_url: str | None,
    source_index: int,
) -> list[tuple[JsonObject, str | None, int]]:
    if resource.get("resourceType") != "Bundle":
        return [(resource, full_url, source_index)]

    flattened: list[tuple[JsonObject, str | None, int]] = []
    entries = resource.get("entry", [])
    if not isinstance(entries, list):
        raise RecordError("Bundle.entry must be an array")
    for entry_index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        nested = entry.get("resource")
        if not isinstance(nested, dict):
            continue
        nested_resource = cast(JsonObject, nested)
        if nested_resource.get("resourceType") == "OperationOutcome":
            continue
        entry_url = entry.get("fullUrl")
        alias = entry_url if isinstance(entry_url, str) else None
        flattened.extend(_flatten_resource(nested_resource, alias, entry_index))
    return flattened


def _validate_resource(resource: JsonObject, source_name: str, source_index: int) -> None:
    resource_type = resource.get("resourceType")
    if not isinstance(resource_type, str) or not resource_type:
        raise RecordError(f"Missing resourceType in {source_name} at record {source_index}")
    if not resource_type[0].isupper() or not resource_type.isalnum():
        raise RecordError(
            f"Invalid resourceType {resource_type!r} in {source_name} at record {source_index}"
        )


def _select_newer(
    first: ResourceRecord,
    second: ResourceRecord,
) -> tuple[ResourceRecord | None, ResourceRecord]:
    if first.last_updated and second.last_updated:
        if second.last_updated > first.last_updated:
            return second, first
        if first.last_updated > second.last_updated:
            return first, second
    return None, second


def _record_sort_key(record: ResourceRecord) -> tuple[str, str, str, str]:
    return (
        record.resource_type,
        record.resource_id or "",
        record.last_updated or "",
        record.content_hash,
    )


def _relative_name(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name
