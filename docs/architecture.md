# Architecture

`fhir-extractor` separates acquisition, durable storage, and rendering. The current sources are
local FHIR files and Epic MyChart through standalone SMART on FHIR.

## Data flow

```text
local NDJSON/Bundle ───────┐
                           ├─> immutable raw export ─> canonical NDJSON ─> Markdown
Epic patient-facing FHIR ──┘          │                                      │
                                      ├─> manifest and provenance            └─> attachments
                                      └─> original source files
```

A live export writes the server's Bundle pages to a temporary staging directory. The same storage
path used by local imports then copies those source files into an immutable export and writes
canonical per-resource NDJSON. The staging directory is removed afterward.

## Storage layers

Each export lives under `data/exports/<export-id>/`:

- `source/` preserves the input files or raw API response Bundles.
- `fhir/<ResourceType>.ndjson` contains one canonical resource per line.
- `attachments/` contains decoded inline attachments and fetched Binary content.
- `manifest.json` records source kind, source name, resource counts, aliases, provenance, and
  warnings. It never records access tokens.

Canonical resources are deduplicated by resource type/ID and content hash. Bundle entries that are
`OperationOutcome` resources are transport metadata, not clinical records: they remain in the raw
source but are excluded from canonical output. This prevents informational or authorization
messages from becoming notes.

## Live FHIR acquisition

The live client is read-only and uses these controls:

- Authorization code with PKCE S256 and no `offline_access`.
- HTTPS for discovery, authorization, token, and FHIR requests.
- Same-origin checks before every request carrying the bearer token.
- Pagination through `Bundle.link` `next` links.
- Resource selection from the scopes actually granted by the server.
- Category-filtered searches where the granted scopes include query filters, such as Observation
  laboratory and vital-signs categories.
- Reference-only fetches for supporting resources such as Practitioner, Organization, Medication,
  and Binary.
- DocumentReference and Media attachment URL handling for same-origin FHIR Binary references.

The client does not send the access token to a different host. Cross-origin attachment URLs are
reported as warnings rather than fetched with credentials.

## Rendering

Rendering is deterministic and does not call an LLM. Each note has:

1. YAML properties for Obsidian and downstream processing.
2. A human-readable rendering of the resource.
3. A collapsed JSON section containing the complete resource, except binary `data` payloads are
   replaced by a size marker. The raw export retains the original bytes.

Observations have specialized rendering for values, units, codings, components, interpretations,
and reference ranges. Documents include decoded text where available and links to extracted
attachments. Unknown resource types use a generic field renderer rather than being dropped.

Filenames use the source date without timezone shifting and a factual title. Collisions receive a
stable resource-type/content suffix. A render manifest tracks generated files so rerenders remove
only unchanged files previously produced by the tool; user-edited notes are preserved.

When multiple organizations write to the same output directory, the manifest tracks each file's
source organization. Notes from other organizations are preserved, and a filename collision gets a
deterministic `(Organization Name)` suffix. Stale cleanup only removes files owned by the
organization currently being rendered. Legacy manifests from earlier versions are treated as
unknown-source files and preserved.

## Lab projection

The `labs` command is a separate, lightweight projection over canonical `Observation` resources.
It selects laboratory-category Observations in an inclusive date range, expands report and
component panel structures, and emits compact Markdown or JSONL. It does not parse the rendered
notes, infer reference ranges, or call an LLM. See [Lab Summaries](labs.md).

## Deliberate limitations

- No refresh tokens or unattended scheduling. Each export is interactive.
- No PDF, image, C-CDA, or EHI importer yet. PDFs are preserved when present as attachments but
  are not OCRed or text-extracted in this version.
- No clinical interpretation, inferred reference ranges, unit conversion, or diagnosis.
- Coverage depends on the APIs enabled in the Epic app and the organization's patient-facing
  authorization policy.
