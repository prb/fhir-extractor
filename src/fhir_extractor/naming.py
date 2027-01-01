"""Deterministic, cross-platform note names."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

from fhir_extractor.records import ResourceRecord

_MAX_STEM_LENGTH = 160
_INVALID_FILENAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f\[\]#^]')
_WHITESPACE = re.compile(r"\s+")
_RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


@dataclass(frozen=True, slots=True)
class NoteDescription:
    """The resource-specific inputs used to name and describe a note."""

    record: ResourceRecord
    title: str
    clinical_date: str | None
    tags: tuple[str, ...]
    properties: dict[str, object]

    @property
    def desired_stem(self) -> str:
        date_prefix = filename_date(self.clinical_date)
        title = safe_filename(self.title)
        return f"{date_prefix} {title}" if date_prefix else f"Undated {title}"


@dataclass(frozen=True, slots=True)
class NoteName:
    """The final filename allocated to a resource."""

    record: ResourceRecord
    description: NoteDescription
    filename: str

    @property
    def stem(self) -> str:
        return self.filename.removesuffix(".md")


def allocate_note_names(
    descriptions: list[NoteDescription],
    reserved_paths: set[str] | None = None,
    collision_suffix: str | None = None,
) -> list[NoteName]:
    """Allocate flat filenames, adding stable suffixes only for collisions."""

    reserved = {path.casefold() for path in (reserved_paths or set())}
    used: set[str] = set(reserved)
    names: list[NoteName] = []
    ordered = sorted(
        descriptions,
        key=lambda item: (
            item.desired_stem.casefold(),
            item.record.resource_type,
            item.record.resource_id or "",
            item.record.content_hash,
        ),
    )

    for description in ordered:
        stem = _truncate_stem(description.desired_stem)
        candidate = f"{stem}.md"
        if candidate.casefold() in used:
            if candidate.casefold() in reserved and collision_suffix and collision_suffix.strip():
                suffix = f" ({safe_filename(collision_suffix, max_length=40)})"
                candidate = f"{_truncate_stem(stem, len(suffix))}{suffix}.md"
            if candidate.casefold() in used:
                resource_label = _safe_component(description.record.resource_type)
                short_hash = description.record.content_hash[:10]
                suffix = f" ({resource_label} {short_hash})"
                candidate = f"{_truncate_stem(stem, len(suffix))}{suffix}.md"
        counter = 2
        while candidate.casefold() in used:
            suffix = f" ({counter})"
            candidate = f"{_truncate_stem(stem, len(suffix))}{suffix}.md"
            counter += 1
        used.add(candidate.casefold())
        names.append(NoteName(description.record, description, candidate))
    return names


def filename_date(value: str | None) -> str | None:
    """Keep the source date's precision without timezone-shifting it."""

    if not value:
        return None
    date_part = value.split("T", 1)[0]
    if re.fullmatch(r"\d{4}", date_part):
        return date_part
    if re.fullmatch(r"\d{4}-\d{2}", date_part):
        return date_part
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_part):
        return date_part
    return None


def safe_filename(value: str, max_length: int = _MAX_STEM_LENGTH) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    cleaned = _INVALID_FILENAME_CHARACTERS.sub("-", normalized)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip(" .")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned or "Untitled"
    if cleaned.split(".", 1)[0].upper() in _RESERVED_WINDOWS_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned[:max_length].rstrip(" .") or "Untitled"


def note_link(note_name: NoteName) -> str:
    title = note_name.description.title.replace("|", "-")
    return f"[[{note_name.stem}|{title}]]"


def _truncate_stem(stem: str, suffix_length: int = 0) -> str:
    available = max(20, _MAX_STEM_LENGTH - suffix_length)
    truncated = stem[:available].rstrip(" .")
    if len(stem) > available and " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0].rstrip(" .")
    return truncated or "Untitled"


def _safe_component(value: str) -> str:
    return safe_filename(value, max_length=40).replace(" ", "-")


def stable_suffix(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]
