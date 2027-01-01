from __future__ import annotations

import json

from hypothesis import given
from hypothesis import strategies as st

from fhir_extractor.formatters import (
    codeable_text,
    format_quantity,
    format_range,
    sanitize_resource_for_json_view,
    table_cell,
)
from fhir_extractor.views import build_generic_view


def test_codeable_concept_prefers_text_then_display_then_code() -> None:
    assert codeable_text({"text": "A1C", "coding": [{"display": "Other"}]}) == "A1C"
    assert codeable_text({"coding": [{"display": "Hemoglobin A1c", "code": "4548-4"}]}) == (
        "Hemoglobin A1c"
    )
    assert codeable_text({"coding": [{"code": "4548-4"}]}) == "4548-4"
    assert codeable_text({}) == ""


def test_quantities_and_reference_ranges_keep_source_units() -> None:
    assert format_quantity({"value": 5.4, "unit": "%"}) == "5.4 %"
    assert format_quantity({"comparator": "<", "value": 1, "code": "mg"}) == "<1 mg"
    assert (
        format_range(
            {
                "low": {"value": 4.0, "unit": "%"},
                "high": {"value": 5.6, "unit": "%"},
            }
        )
        == "Low: 4.0 %; High: 5.6 %"
    )


def test_table_cell_escapes_pipes_and_newlines() -> None:
    assert table_cell("a|b\nc") == "a\\|b<br>c"
    assert table_cell("<script>") == "&lt;script&gt;"


def test_cooked_json_replaces_binary_data_but_preserves_metadata() -> None:
    resource = {
        "resourceType": "DocumentReference",
        "id": "doc1",
        "content": [
            {
                "attachment": {
                    "contentType": "application/pdf",
                    "title": "Report",
                    "data": "A" * 10_000,
                }
            }
        ],
    }

    sanitized = sanitize_resource_for_json_view(resource)
    attachment = sanitized["content"][0]["attachment"]
    assert attachment["contentType"] == "application/pdf"
    assert attachment["title"] == "Report"
    assert attachment["data"] == "<10000 base64 characters; see the raw export>"
    assert json.loads(json.dumps(sanitized))


def test_cooked_json_preserves_sampled_observation_data() -> None:
    resource = {
        "resourceType": "Observation",
        "id": "sampled",
        "valueSampledData": {
            "origin": {"value": 0, "unit": "mV"},
            "period": 10,
            "dimensions": 1,
            "data": "1 2 3 4",
        },
    }

    sanitized = sanitize_resource_for_json_view(resource)
    assert sanitized["valueSampledData"]["data"] == "1 2 3 4"


@given(
    st.dictionaries(
        keys=st.text(min_size=1, max_size=20),
        values=st.recursive(
            st.none() | st.booleans() | st.integers() | st.text(max_size=30),
            lambda children: (
                st.lists(children, max_size=3)
                | st.dictionaries(st.text(min_size=1, max_size=20), children, max_size=3)
            ),
            max_leaves=10,
        ),
        max_size=10,
    )
)
def test_generic_view_accounts_for_every_top_level_field(resource_data: dict[str, object]) -> None:
    resource = {"resourceType": "Basic", "id": "generated", **resource_data}
    view = build_generic_view(resource)

    expected = set(resource) - {"resourceType", "id", "meta", "text", "status"}
    assert {field.name for field in view.fields} == expected
