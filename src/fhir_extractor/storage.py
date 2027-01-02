"""Durable raw exports and their manifests."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast

from fhir_extractor.records import (
    ImportBatch,
    JsonObject,
    RecordError,
    ResourceRecord,
    SourceInput,
    canonical_json,
    collect_source_inputs,
    normalize_records,
)

EXPORT_SCHEMA_VERSION = 1


class SourceFileData(TypedDict):
    path: str
    sha256: str
    size_bytes: int
    resource_count: int


class AttachmentData(TypedDict):
    resource: str
    content_index: int
    path: str
    content_type: str | None
    title: str | None
    size_bytes: int
    sha256: str


class ResourceProvenanceData(TypedDict):
    resource: str
    content_sha256: str
    source: str
    source_index: int
    aliases: list[str]


class ExportManifestData(TypedDict):
    schema_version: int
    export_id: str
    created_at: str
    source_kind: str
    source_name: str
    resource_total: int
    resource_counts: dict[str, int]
    source_files: list[SourceFileData]
    aliases: dict[str, str]
    records: list[ResourceProvenanceData]
    attachments: list[AttachmentData]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class ExportResult:
    export_id: str
    export_dir: Path
    resource_total: int
    resource_counts: dict[str, int]
    warnings: tuple[str, ...]


def create_export(
    source: Path,
    data_dir: Path,
    source_name: str,
    source_kind: str = "local-fhir-import",
    extra_warnings: list[str] | None = None,
) -> ExportResult:
    """Import a local FHIR source into an immutable, timestamped raw export."""

    source_inputs, collection_warnings = collect_source_inputs(source)
    batch = normalize_records(source_inputs)
    if not batch.records:
        raise RecordError(f"No FHIR resources found in: {source}")

    batch.warnings = [
        *collection_warnings,
        *batch.warnings,
        *(extra_warnings or []),
    ]
    exports_dir = data_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    temporary_dir = Path(tempfile.mkdtemp(prefix=".tmp-export-", dir=exports_dir))
    try:
        source_files = _copy_source_files(source_inputs, temporary_dir, batch)
        resource_counts = dict(sorted(Counter(r.resource_type for r in batch.records).items()))
        _write_canonical_resources(batch.records, temporary_dir / "fhir")
        attachments = _extract_attachments(batch.records, temporary_dir)

        created_at = datetime.now(UTC)
        export_id = _available_export_id(exports_dir, created_at)
        manifest: ExportManifestData = {
            "schema_version": EXPORT_SCHEMA_VERSION,
            "export_id": export_id,
            "created_at": created_at.isoformat().replace("+00:00", "Z"),
            "source_kind": source_kind,
            "source_name": source_name,
            "resource_total": len(batch.records),
            "resource_counts": resource_counts,
            "source_files": source_files,
            "aliases": dict(sorted(batch.aliases.items())),
            "records": _record_provenance(batch.records),
            "attachments": attachments,
            "warnings": batch.warnings,
        }
        _write_json(temporary_dir / "manifest.json", manifest)

        final_dir = exports_dir / export_id
        os.replace(temporary_dir, final_dir)
    except BaseException:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise

    return ExportResult(
        export_id=export_id,
        export_dir=final_dir,
        resource_total=len(batch.records),
        resource_counts=resource_counts,
        warnings=tuple(batch.warnings),
    )


def load_manifest(export_dir: Path) -> ExportManifestData:
    manifest_path = export_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RecordError(f"Export manifest not found: {manifest_path}")
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecordError(f"Could not read export manifest: {manifest_path}") from error
    if not isinstance(value, dict):
        raise RecordError(f"Invalid export manifest: {manifest_path}")
    manifest = cast(ExportManifestData, value)
    if manifest.get("schema_version") != EXPORT_SCHEMA_VERSION:
        raise RecordError(
            f"Unsupported export schema in {manifest_path}: {manifest.get('schema_version')!r}"
        )
    return manifest


def load_canonical_records(export_dir: Path) -> list[ResourceRecord]:
    """Load canonical resources without reinterpreting their contents."""

    fhir_dir = export_dir / "fhir"
    if not fhir_dir.is_dir():
        raise RecordError(f"Canonical FHIR directory not found: {fhir_dir}")

    manifest = load_manifest(export_dir)
    provenance_by_hash = {item["content_sha256"]: item for item in manifest["records"]}
    records: list[ResourceRecord] = []
    for path in sorted(fhir_dir.glob("*.ndjson")):
        source_input = SourceInput(path, f"fhir/{path.name}")
        batch = normalize_records([source_input])
        for record in batch.records:
            provenance = provenance_by_hash.get(record.content_hash)
            if provenance is not None:
                record = ResourceRecord(
                    resource=record.resource,
                    source_name=provenance["source"],
                    source_index=provenance["source_index"],
                    aliases=tuple(provenance["aliases"]),
                )
            records.append(record)
    records.sort(
        key=lambda record: (record.resource_type, record.resource_id or "", record.content_hash)
    )
    return records


def list_exports(data_dir: Path) -> list[Path]:
    exports_dir = data_dir / "exports"
    if not exports_dir.is_dir():
        return []
    return sorted(
        (
            path
            for path in exports_dir.iterdir()
            if path.is_dir()
            and not path.name.startswith(".")
            and (path / "manifest.json").is_file()
        ),
        key=lambda path: path.name,
    )


def find_latest_export(data_dir: Path) -> Path:
    exports_dir = data_dir / "exports"
    candidates = list_exports(data_dir)
    if not candidates:
        raise RecordError(f"No exports found in: {exports_dir}")
    return max(candidates, key=lambda path: path.name)


def _copy_source_files(
    source_inputs: list[SourceInput],
    export_dir: Path,
    batch: ImportBatch,
) -> list[SourceFileData]:
    source_root = export_dir / "source"
    source_root.mkdir()
    source_files: list[SourceFileData] = []

    for source_input in source_inputs:
        destination = _safe_descendant(source_root, source_input.archive_name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_input.path, destination)
        contents = source_input.path.read_bytes()
        source_files.append(
            {
                "path": source_input.archive_name,
                "sha256": hashlib.sha256(contents).hexdigest(),
                "size_bytes": len(contents),
                "resource_count": batch.source_counts.get(source_input.archive_name, 0),
            }
        )
    return source_files


def _write_canonical_resources(records: list[ResourceRecord], fhir_dir: Path) -> None:
    fhir_dir.mkdir()
    grouped: dict[str, list[ResourceRecord]] = {}
    for record in records:
        grouped.setdefault(record.resource_type, []).append(record)

    for resource_type, resource_records in sorted(grouped.items()):
        path = fhir_dir / f"{resource_type}.ndjson"
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for record in resource_records:
                handle.write(canonical_json(record.resource))
                handle.write("\n")


def _extract_attachments(
    records: list[ResourceRecord],
    export_dir: Path,
) -> list[AttachmentData]:
    attachments: list[AttachmentData] = []
    for record in records:
        if record.resource_type == "DocumentReference":
            content_items = _dict_list(record.resource.get("content"))
            for index, content in enumerate(content_items):
                attachment = content.get("attachment")
                if isinstance(attachment, dict):
                    extracted = _extract_attachment(
                        record, index, cast(JsonObject, attachment), export_dir
                    )
                    if extracted:
                        attachments.append(extracted)
        elif record.resource_type in {"Media", "DiagnosticReport"}:
            content_items = _dict_list(record.resource.get("media"))
            for index, media in enumerate(content_items):
                attachment = media.get("content") or media.get("link")
                if isinstance(attachment, dict):
                    extracted = _extract_attachment(
                        record, index, cast(JsonObject, attachment), export_dir
                    )
                    if extracted:
                        attachments.append(extracted)
        elif record.resource_type == "Binary":
            data = record.resource.get("data")
            if isinstance(data, str) and data:
                binary_attachment: JsonObject = {"data": data}
                content_type = record.resource.get("contentType")
                if isinstance(content_type, str):
                    binary_attachment["contentType"] = content_type
                extracted = _extract_attachment(record, 0, binary_attachment, export_dir)
                if extracted:
                    attachments.append(extracted)
    return attachments


def _extract_attachment(
    record: ResourceRecord,
    content_index: int,
    attachment: JsonObject,
    export_dir: Path,
) -> AttachmentData | None:
    encoded = attachment.get("data")
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        decoded = base64.b64decode("".join(encoded.split()), validate=True)
    except binascii.Error, ValueError:
        return None

    content_type = _optional_string(attachment.get("contentType"))
    title = _optional_string(attachment.get("title"))
    digest = hashlib.sha256(decoded).hexdigest()
    resource_label = _safe_path_component(record.identity or record.resource_type)
    extension = _extension_for(content_type, title)
    stem = _safe_path_component(title or f"attachment-{content_index + 1}")
    filename = (
        f"{digest[:12]}-{stem}"
        if Path(stem).suffix.lower() == extension.lower()
        else f"{digest[:12]}-{stem}{extension}"
    )
    relative_path = Path("attachments") / resource_label / filename
    destination = _safe_descendant(export_dir, str(relative_path))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(decoded)
    return {
        "resource": record.identity or record.resource_type,
        "content_index": content_index,
        "path": str(relative_path),
        "content_type": content_type,
        "title": title,
        "size_bytes": len(decoded),
        "sha256": digest,
    }


def _available_export_id(exports_dir: Path, created_at: datetime) -> str:
    base = created_at.strftime("%Y%m%dT%H%M%SZ")
    candidate = base
    suffix = 2
    while (exports_dir / candidate).exists():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _record_provenance(records: list[ResourceRecord]) -> list[ResourceProvenanceData]:
    return [
        {
            "resource": record.identity or f"{record.resource_type}#anonymous",
            "content_sha256": record.content_hash,
            "source": record.source_name,
            "source_index": record.source_index,
            "aliases": list(record.aliases),
        }
        for record in records
    ]


def _write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _safe_descendant(root: Path, relative_path: str) -> Path:
    destination = (root / relative_path).resolve()
    root_resolved = root.resolve()
    if destination != root_resolved and root_resolved not in destination.parents:
        raise RecordError(f"Unsafe output path: {relative_path}")
    return destination


def _safe_path_component(value: str) -> str:
    safe = "".join(
        character if character.isalnum() or character in " -_.()" else "-" for character in value
    )
    safe = "-".join(safe.split())
    return safe.strip(" .-_")[:120] or "record"


def _extension_for(content_type: str | None, title: str | None) -> str:
    if title and Path(title).suffix:
        return Path(title).suffix[:20]
    extensions = {
        "application/pdf": ".pdf",
        "text/plain": ".txt",
        "text/html": ".html",
        "application/json": ".json",
        "application/fhir+json": ".json",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/tiff": ".tiff",
    }
    if content_type:
        return extensions.get(content_type.split(";", 1)[0].strip().lower(), ".bin")
    return ".bin"


def _dict_list(value: object) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    return [cast(JsonObject, item) for item in value if isinstance(item, dict)]


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None
