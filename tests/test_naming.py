from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from fhir_extractor.naming import (
    NoteDescription,
    allocate_note_names,
    filename_date,
    safe_filename,
)
from fhir_extractor.records import ResourceRecord


@given(st.text(max_size=300))
def test_safe_filename_is_nonempty_and_cross_platform_safe(value: str) -> None:
    filename = safe_filename(value)

    assert filename
    assert len(filename) <= 160
    assert not filename.endswith((".", " "))
    assert not any(character in filename for character in '<>:"/\\|?*[]#^')
    assert all(ord(character) >= 32 for character in filename)


@given(st.text(min_size=1, max_size=50))
def test_colliding_titles_get_stable_unique_names(title: str) -> None:
    first = ResourceRecord(
        {"resourceType": "Observation", "id": "first", "code": {"text": title}},
        "synthetic.ndjson",
        1,
    )
    second = ResourceRecord(
        {"resourceType": "Observation", "id": "second", "code": {"text": title}},
        "synthetic.ndjson",
        2,
    )
    descriptions = [
        NoteDescription(first, title, "2026-12-31", (), {}),
        NoteDescription(second, title, "2026-12-31", (), {}),
    ]

    names = allocate_note_names(descriptions)
    repeated = allocate_note_names(list(reversed(descriptions)))

    assert len({name.filename for name in names}) == 2
    assert {name.filename for name in names} == {name.filename for name in repeated}
    assert all(name.filename.endswith(".md") for name in names)


def test_reserved_paths_get_organization_suffix() -> None:
    record = ResourceRecord(
        {"resourceType": "Observation", "id": "same", "code": {"text": "Same"}},
        "synthetic.ndjson",
        1,
    )
    description = NoteDescription(record, "Same", "2026-12-31", (), {})

    names = allocate_note_names(
        [description],
        reserved_paths={"2026-12-31 Same.md"},
        collision_suffix="Org B",
    )

    assert [name.filename for name in names] == ["2026-12-31 Same [Org B].md"]
    assert filename_date("2026-12-31T23:30:00-05:00") == "2026-12-31"
    assert filename_date("2026-12") == "2026-12"
    assert filename_date("2026") == "2026"
    assert filename_date("not-a-date") is None
    assert filename_date(None) is None


def test_safe_filename_handles_reserved_and_long_names() -> None:
    assert safe_filename("CON") == "_CON"
    assert safe_filename("A/B: C?") == "A-B- C-"
    assert len(safe_filename("word " * 100)) <= 160
