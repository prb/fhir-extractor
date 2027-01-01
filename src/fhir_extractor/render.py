"""Render archived FHIR resources into deterministic Obsidian notes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from fhir_extractor.formatters import (
    as_dict,
    as_string,
    heading_text,
    json_code,
    markdown_text,
    normalize_markdown,
    sanitize_resource_for_json_view,
    table_cell,
)
from fhir_extractor.naming import (
    NoteName,
    allocate_note_names,
    note_link,
    safe_filename,
)
from fhir_extractor.records import JsonObject, RecordError, ResourceRecord
from fhir_extractor.storage import (
    AttachmentData,
    ExportManifestData,
    load_canonical_records,
    load_manifest,
)
from fhir_extractor.views import (
    build_diagnostic_report_view,
    build_document_reference_view,
    build_generic_view,
    build_observation_view,
    describe_resource,
)

RENDER_SCHEMA_VERSION = 2
LEGACY_RENDER_SCHEMA_VERSION = 1
RENDER_MANIFEST_NAME = ".fhir-extractor-render.json"


class RenderedFileData(TypedDict):
    sha256: str
    size_bytes: int
    export_id: str
    source_name: str | None


class RenderManifestData(TypedDict):
    schema_version: int
    export_id: str
    source_name: str
    rendered_at: str
    include_source_json: bool
    files: dict[str, RenderedFileData]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class RenderResult:
    export_id: str
    output_dir: Path
    markdown_files: tuple[str, ...]
    attachment_files: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(slots=True)
class _RenderPlan:
    notes: dict[str, bytes]
    attachments: dict[str, bytes]
    warnings: list[str]


def render_export(
    export_dir: Path,
    output_dir: Path,
    include_source_json: bool = True,
) -> RenderResult:
    """Render an export into a flat Markdown directory with a managed manifest."""

    export_dir = export_dir.resolve()
    output_dir = output_dir.resolve()
    manifest = load_manifest(export_dir)
    records = load_canonical_records(export_dir)
    if not records:
        raise RecordError(f"No canonical resources found in: {export_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    previous_manifest = _read_render_manifest(output_dir)
    source_name = manifest["source_name"]
    reserved_paths = _reserved_paths(previous_manifest, source_name)

    registry, aliases = _build_registry(records, manifest)
    descriptions = [describe_resource(record, registry) for record in records]
    note_names = allocate_note_names(
        descriptions,
        reserved_paths=reserved_paths,
        collision_suffix=source_name,
    )
    notes_by_identity = _notes_by_identity(note_names)
    attachments_by_content = _attachments_by_content(manifest)

    plan = _build_render_plan(
        export_dir=export_dir,
        manifest=manifest,
        note_names=note_names,
        notes_by_identity=notes_by_identity,
        registry=registry,
        aliases=aliases,
        attachments_by_content=attachments_by_content,
        environment=_template_environment(),
        include_source_json=include_source_json,
    )

    warnings = [
        *plan.warnings,
        *_remove_stale_files(output_dir, previous_manifest, source_name, plan),
    ]
    _write_managed_files(output_dir, plan)

    render_manifest = _build_render_manifest(
        previous_manifest=previous_manifest,
        export_id=manifest["export_id"],
        source_name=source_name,
        include_source_json=include_source_json,
        plan=plan,
        warnings=warnings,
    )
    _write_json(output_dir / RENDER_MANIFEST_NAME, render_manifest)

    return RenderResult(
        export_id=manifest["export_id"],
        output_dir=output_dir,
        markdown_files=tuple(sorted(plan.notes)),
        attachment_files=tuple(sorted(plan.attachments)),
        warnings=tuple(warnings),
    )


def _build_registry(
    records: list[ResourceRecord],
    manifest: ExportManifestData,
) -> tuple[dict[str, JsonObject], dict[str, str]]:
    registry: dict[str, JsonObject] = {}
    for record in records:
        if record.identity and record.identity not in registry:
            registry[record.identity] = record.resource
    for alias, identity in manifest["aliases"].items():
        if identity in registry:
            registry[alias] = registry[identity]
    return registry, manifest["aliases"]


def _notes_by_identity(note_names: list[NoteName]) -> dict[str, NoteName]:
    notes: dict[str, NoteName] = {}
    for note in note_names:
        if note.record.identity:
            notes.setdefault(note.record.identity, note)
    return notes


def _attachments_by_content(
    manifest: ExportManifestData,
) -> dict[tuple[str, int], AttachmentData]:
    return {
        (attachment["resource"], attachment["content_index"]): attachment
        for attachment in manifest["attachments"]
    }


def _template_environment() -> Environment:
    environment = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    environment.filters["cell"] = table_cell
    environment.filters["markdown"] = markdown_text
    environment.filters["heading"] = heading_text
    return environment


def _build_render_plan(
    export_dir: Path,
    manifest: ExportManifestData,
    note_names: list[NoteName],
    notes_by_identity: dict[str, NoteName],
    registry: dict[str, JsonObject],
    aliases: dict[str, str],
    attachments_by_content: dict[tuple[str, int], AttachmentData],
    environment: Environment,
    include_source_json: bool,
) -> _RenderPlan:
    notes: dict[str, bytes] = {}
    attachments: dict[str, bytes] = {}
    attachment_links, attachment_warnings = _copy_attachments(
        export_dir, manifest, attachments_by_content, attachments
    )

    for note_name in note_names:
        record = note_name.record
        related_links, unresolved_references = _related_references(
            record, notes_by_identity, aliases
        )
        frontmatter = _frontmatter(
            note_name, manifest["source_name"], manifest["export_id"], aliases
        )
        template_name, context = _template_context(
            record=record,
            note_name=note_name,
            frontmatter=frontmatter,
            related_links=related_links,
            unresolved_references=unresolved_references,
            notes_by_identity=notes_by_identity,
            registry=registry,
            aliases=aliases,
            attachments_by_content=attachments_by_content,
            attachment_links=attachment_links,
            include_source_json=include_source_json,
        )
        template = environment.get_template(template_name)
        try:
            rendered = template.render(context)
        except Exception as error:
            resource_label = record.identity or f"{record.resource_type}/<no id>"
            raise RecordError(f"Could not render {resource_label}: {error}") from error
        notes[note_name.filename] = normalize_markdown(rendered).encode("utf-8")

    return _RenderPlan(
        notes=notes,
        attachments=attachments,
        warnings=attachment_warnings,
    )


def _template_context(
    record: ResourceRecord,
    note_name: NoteName,
    frontmatter: str,
    related_links: list[str],
    unresolved_references: list[str],
    notes_by_identity: dict[str, NoteName],
    registry: dict[str, JsonObject],
    aliases: dict[str, str],
    attachments_by_content: dict[tuple[str, int], AttachmentData],
    attachment_links: dict[str, str],
    include_source_json: bool,
) -> tuple[str, dict[str, object]]:
    base_context: dict[str, object] = {
        "title": note_name.description.title,
        "frontmatter": frontmatter,
        "related_links": related_links,
        "unresolved_references": unresolved_references,
        "source_json": (
            json_code(sanitize_resource_for_json_view(record.resource))
            if include_source_json
            else ""
        ),
    }
    if record.resource_type == "Observation":
        return "observation.md.j2", {
            **base_context,
            "view": build_observation_view(record.resource, registry),
        }
    if record.resource_type == "DiagnosticReport":
        return "diagnostic_report.md.j2", {
            **base_context,
            "view": build_diagnostic_report_view(record.resource, registry),
            "result_links": _result_links(notes_by_identity, aliases),
        }
    if record.resource_type == "DocumentReference":
        return "document_reference.md.j2", {
            **base_context,
            "view": build_document_reference_view(
                record.resource, registry, attachments_by_content
            ),
            "attachment_links": attachment_links,
        }
    return "generic.md.j2", {
        **base_context,
        "view": build_generic_view(record.resource),
    }


def _result_links(
    notes_by_identity: dict[str, NoteName],
    aliases: dict[str, str],
) -> dict[str, str]:
    links = {
        identity: note_link(note)
        for identity, note in notes_by_identity.items()
        if identity.startswith("Observation/")
    }
    for alias, identity in aliases.items():
        if identity in links:
            links[alias] = links[identity]
    return links


def _frontmatter(
    note_name: NoteName,
    source_name: str,
    export_id: str,
    aliases: dict[str, str],
) -> str:
    record = note_name.record
    description = note_name.description
    properties: dict[str, object] = {
        "title": description.title,
        "date": description.clinical_date,
        "resource_type": record.resource_type,
        "resource_id": record.resource_id,
        "source": source_name,
        "source_export": export_id,
        "source_record": f"{record.source_name}#{record.source_index}",
        "content_sha256": record.content_hash,
        "tags": list(description.tags),
    }
    properties.update(description.properties)
    codes = _machine_codes(record.resource)
    if codes:
        properties["codes"] = codes
    for alias, identity in aliases.items():
        if identity == record.identity:
            properties["bundle_full_url"] = alias
            break
    compact = {
        key: value
        for key, value in properties.items()
        if value is not None and value != [] and value != ""
    }
    return yaml.safe_dump(
        compact,
        allow_unicode=True,
        sort_keys=False,
        width=1_000,
    ).strip()


def _machine_codes(resource: JsonObject) -> list[str]:
    codes: list[str] = []

    def visit(value: object) -> None:
        if isinstance(value, dict):
            coding_values = value.get("coding")
            if isinstance(coding_values, list):
                for coding in coding_values:
                    coding_dict = as_dict(coding)
                    if coding_dict is None:
                        continue
                    code = as_string(coding_dict.get("code"))
                    if not code:
                        continue
                    system = as_string(coding_dict.get("system"))
                    entry = f"{system}|{code}" if system else code
                    if entry not in codes:
                        codes.append(entry)
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    visit(resource)
    return codes


def _related_references(
    record: ResourceRecord,
    notes_by_identity: dict[str, NoteName],
    aliases: dict[str, str],
) -> tuple[list[str], list[str]]:
    references: list[tuple[str, str]] = []

    def visit(value: object) -> None:
        if isinstance(value, dict):
            target = as_string(value.get("reference"))
            if target:
                display = as_string(value.get("display")) or target
                references.append((target, display))
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    visit(record.resource)
    related: dict[str, str] = {}
    unresolved: dict[str, str] = {}
    for target, display in references:
        if target.startswith("#") or target == record.identity:
            continue
        identity = aliases.get(target, target)
        note = notes_by_identity.get(identity)
        if note is not None:
            related[identity] = note_link(note)
        else:
            unresolved[target] = display
    return (
        [related[key] for key in sorted(related)],
        [f"{unresolved[key]} (`{key}`)" for key in sorted(unresolved)],
    )


def _attachment_source_directory(source_name: str) -> str:
    label = safe_filename(source_name or "Unknown", max_length=40)
    digest = hashlib.sha256(source_name.encode()).hexdigest()[:8]
    return f"{label}-{digest}"


def _copy_attachments(
    export_dir: Path,
    manifest: ExportManifestData,
    attachments_by_content: dict[tuple[str, int], AttachmentData],
    output: dict[str, bytes],
) -> tuple[dict[str, str], list[str]]:
    links: dict[str, str] = {}
    warnings: list[str] = []
    for attachment in attachments_by_content.values():
        source = _safe_export_path(export_dir, attachment["path"])
        if not source.is_file():
            warnings.append(f"Attachment is missing from the raw export: {attachment['path']}")
            continue
        attachment_path = Path(attachment["path"])
        try:
            relative_path = attachment_path.relative_to("attachments")
        except ValueError:
            relative_path = Path(attachment_path.name)
        output_path = (
            Path("_attachments")
            / _attachment_source_directory(manifest["source_name"])
            / manifest["export_id"]
            / relative_path
        )
        output[output_path.as_posix()] = source.read_bytes()
        links[attachment["path"]] = _quote_path(output_path.as_posix())
    return links, warnings


def _safe_export_path(export_dir: Path, relative_path: str) -> Path:
    path = (export_dir / relative_path).resolve()
    if path != export_dir and export_dir not in path.parents:
        raise RecordError(f"Unsafe attachment path: {relative_path}")
    return path


def _reserved_paths(
    previous_manifest: RenderManifestData | None,
    source_name: str,
) -> set[str]:
    if previous_manifest is None:
        return set()
    return {
        path
        for path, data in previous_manifest["files"].items()
        if data.get("source_name") != source_name
    }


def _build_render_manifest(
    previous_manifest: RenderManifestData | None,
    export_id: str,
    source_name: str,
    include_source_json: bool,
    plan: _RenderPlan,
    warnings: list[str],
) -> RenderManifestData:
    files: dict[str, RenderedFileData] = {}
    if previous_manifest is not None:
        files.update(
            {
                path: data
                for path, data in previous_manifest["files"].items()
                if data.get("source_name") != source_name
            }
        )
    for path, contents in sorted({**plan.notes, **plan.attachments}.items()):
        files[path] = {
            "sha256": hashlib.sha256(contents).hexdigest(),
            "size_bytes": len(contents),
            "export_id": export_id,
            "source_name": source_name,
        }
    return {
        "schema_version": RENDER_SCHEMA_VERSION,
        "export_id": export_id,
        "source_name": source_name,
        "rendered_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "include_source_json": include_source_json,
        "files": dict(sorted(files.items())),
        "warnings": warnings,
    }


def _remove_stale_files(
    output_dir: Path,
    previous_manifest: RenderManifestData | None,
    source_name: str,
    plan: _RenderPlan,
) -> list[str]:
    if previous_manifest is None:
        return []
    current_files = {**plan.notes, **plan.attachments}
    warnings: list[str] = []
    for relative_path, previous_file in previous_manifest["files"].items():
        if relative_path in current_files:
            continue
        if previous_file.get("source_name") != source_name:
            continue
        path = _safe_output_path(output_dir, relative_path)
        if not path.is_file():
            continue
        current_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        if current_hash == previous_file["sha256"]:
            path.unlink()
        else:
            warnings.append(f"Kept modified stale file: {relative_path}")
    return warnings


def _write_managed_files(output_dir: Path, plan: _RenderPlan) -> None:
    for relative_path, contents in {**plan.notes, **plan.attachments}.items():
        path = _safe_output_path(output_dir, relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)


def _safe_output_path(output_dir: Path, relative_path: str) -> Path:
    path = (output_dir / relative_path).resolve()
    if path != output_dir and output_dir not in path.parents:
        raise RecordError(f"Unsafe generated path: {relative_path}")
    return path


def _read_render_manifest(output_dir: Path) -> RenderManifestData | None:
    path = output_dir / RENDER_MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("schema_version") not in {
        RENDER_SCHEMA_VERSION,
        LEGACY_RENDER_SCHEMA_VERSION,
    }:
        return None
    raw_files = value.get("files")
    if not isinstance(raw_files, dict):
        return None

    top_export_id = value.get("export_id")
    top_export_id = top_export_id if isinstance(top_export_id, str) else ""
    top_source_name = value.get("source_name")
    top_source_name = top_source_name if isinstance(top_source_name, str) else None
    files: dict[str, RenderedFileData] = {}
    for relative_path, raw_file in raw_files.items():
        if not isinstance(relative_path, str) or not isinstance(raw_file, dict):
            continue
        sha256 = raw_file.get("sha256")
        size_bytes = raw_file.get("size_bytes")
        if not isinstance(sha256, str) or not isinstance(size_bytes, int):
            continue
        export_id = raw_file.get("export_id")
        source_name = raw_file.get("source_name")
        files[relative_path] = {
            "sha256": sha256,
            "size_bytes": size_bytes,
            "export_id": export_id if isinstance(export_id, str) else top_export_id,
            "source_name": source_name if isinstance(source_name, str) else None,
        }
    warnings = value.get("warnings")
    rendered_at = value.get("rendered_at")
    rendered_at = rendered_at if isinstance(rendered_at, str) else ""
    manifest: RenderManifestData = {
        "schema_version": RENDER_SCHEMA_VERSION,
        "export_id": top_export_id,
        "source_name": top_source_name or "",
        "rendered_at": rendered_at,
        "include_source_json": bool(value.get("include_source_json", True)),
        "files": files,
        "warnings": (
            [item for item in warnings if isinstance(item, str)]
            if isinstance(warnings, list)
            else []
        ),
    }
    return manifest


def _write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _quote_path(path: str) -> str:
    return "/".join(quote(part) for part in path.split("/"))


__all__ = ["RenderResult", "render_export"]
