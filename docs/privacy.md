# Privacy and Security

`fhir-extractor` processes health records locally. It has no telemetry, analytics, LLM calls, or
background upload service. Network traffic is limited to Epic/MyChart discovery, authorization,
token exchange, and FHIR reads needed for the requested export.

## Local data locations

- `data/config.toml`: client IDs, which are identifiers rather than secrets.
- `data/tls/`: loopback certificate and private key.
- `data/exports/`: immutable raw exports, canonical NDJSON, attachments, and manifests.
- `data/markdown/`: generated notes and attachment copies.
- `data/labs/`: compact Markdown and JSONL lab summaries.
- `scratch/`: synthetic test outputs and temporary local work.

These paths are gitignored. Do not move real records into tracked source, tests, documentation,
issues, or pull requests. Use synthetic fixtures for tests.

## Credential handling

- MyChart passwords are entered only on the organization's MyChart site. The application never
  receives or stores them.
- Client IDs are not access credentials. Access tokens are kept in memory and discarded when the
  command exits.
- No refresh tokens or client secrets are requested in the current interactive flow.
- FHIR requests require HTTPS and are restricted to the configured FHIR server's origin. A bearer
  token is never sent to a cross-origin reference or attachment host.
- The loopback listener runs only during authorization and uses a locally trusted mkcert
  certificate. Its private key stays under gitignored `data/tls/`.

## Health data in notes

Generated Markdown and attachments contain protected health information. Treat the output
directory and any Obsidian vault containing it as sensitive:

- Review the vault's synchronization and sharing settings before placing notes there.
- Do not publish generated notes, raw exports, screenshots, or manifests.
- Keep attachments in the vault-local `_attachments/` directory if notes link to them.
- Remember that raw exports are immutable and are not automatically deleted by rerendering.

The collapsed JSON section omits binary payloads, but the rest of the resource is still present.
Raw exports and attachment files contain the original bytes and require the same protection as the
notes.

## Public surfaces

Before committing or sharing anything, check for:

- Patient names, identifiers, birth dates, addresses, or activity details
- Access tokens, client secrets, private keys, or session cookies
- Private MyChart URLs, signed attachment URLs, or organization IDs from navigation links
- Real health records in test fixtures, screenshots, issues, or PR descriptions

Use synthetic placeholders in tracked examples. Report aggregate results rather than private
record contents.
