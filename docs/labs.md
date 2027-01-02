# Lab Summaries

The `labs` command creates a lightweight, deterministic projection of laboratory `Observation`
resources from existing canonical exports. It does not contact MyChart and does not read the
rendered per-resource notes. The raw exports remain the source of truth.

## Quick start

```bash
# All lab measurements on one date.
uv run fhir-extractor labs --from 2026-01-15 --to 2026-01-15

# A date range, written as JSONL for downstream processing.
uv run fhir-extractor labs \
  --from 2026-01-01 \
  --to 2026-01-31 \
  --format jsonl

# Only selected measurements, using LOINC codes or exact names.
uv run fhir-extractor labs \
  --from 2026-01-15 \
  --to 2026-01-15 \
  --measurement 4548-4 \
  --measurement "LDL Cholesterol"
```

Output goes to `DATA_DIR/labs` by default (normally `data/labs`). A single-date query writes
`YYYY-MM-DD Lab Summary.md` (or `.jsonl`). A range writes
`YYYY-MM-DD to YYYY-MM-DD Lab Summary.md`. Rerunning with identical content leaves the file
unchanged. If the file exists with different content, the command stops rather than overwriting it;
pass `--force` to replace it.

## Inputs and selection

- `--from` and `--to` are inclusive ISO dates. The effective/collection date is used first, with
  `issued` as a fallback. Dates are not timezone-shifted.
- Without `--measurement`, every laboratory Observation in the range is included. Vital-sign
  Observations are excluded, even if a report references them. Uncategorized Observations are
  included only when a lab report or lab-category parent links to them. `entered-in-error`
  observations and reports are skipped.
- `--measurement` accepts a LOINC code (`4548-4`), a `system|code` pair, or an exact measurement
  name. Repeat it for multiple measurements. Codes are preferable to names across organizations.
- `--source` limits results to a configured source organization name.
- `--export-dir` limits the input to specific raw exports. By default, all exports under
  `DATA_DIR/exports` are considered. When the same source/resource appears in multiple exports,
  the newest export wins.

## Panels and values

The transformer expands:

- `DiagnosticReport.result` references into per-analyte rows.
- `Observation.hasMember` relationships for parent/child panels.
- `Observation.component` values into separate component rows.

Panel names are carried as metadata rather than duplicated as measurements. Values, units,
reference-range text, interpretation, status, and source provenance are preserved. Reference ranges
are not inferred, and a missing interpretation is not treated as normal. A missing value or range
is shown as `—` in Markdown.

## Output formats

Markdown is a compact table with Date, Panel, Measurement, Result, Reference range, and
Interpretation. The Source column appears only when multiple organizations are included; Status
appears only when a result is not final. A date sourced from `issued` is marked `(issued)`.

JSONL contains one object per measurement with:

- `date`, `date_basis`, `effective`, and `issued`
- `source`, `export_id`, and `resource_id`
- `panel`, `measurement`, and `codes`
- `value`
- `reference_ranges` with text, low/high, type, `applies_to`, and age
- `interpretation` and `status`

Both formats are deterministic: results are sorted by date, source, panel, measurement, and resource
ID, and output contains no generated timestamp.
