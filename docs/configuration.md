# Configuration

## Files

| File | Purpose | Tracked? |
|---|---|---|
| `config/organizations.toml` | Public organization names and R4 base URLs | Yes |
| `config/local.example.toml` | Placeholder for local Epic client IDs | Yes |
| `data/config.toml` | Epic production and non-production client IDs | No |
| `data/tls/` | mkcert loopback certificate and private key | No |
| `data/exports/` | Raw exports, canonical NDJSON, attachments, manifests | No |
| `data/markdown/` | Rendered Obsidian notes | No |

`data/` and `scratch/` are gitignored. Do not put real exports, client secrets, private keys, or
tokens in tracked files.

## Organization endpoints

The live exporter reads `config/organizations.toml`:

```toml
[organizations.uw-medicine]
name = "UW Medicine (Washington)"
fhir_base_url = "https://fhir.epic.medical.washington.edu/FHIR-Proxy/api/FHIR/R4/"

[organizations.optum-care-washington]
name = "Optum Care Washington"
fhir_base_url = "https://fhir.myeverettclinic.com/fhir/api/FHIR/R4/"
```

The keys are the values passed to `--organization`. Endpoint URLs are public configuration, not
credentials.

## Client IDs

Copy the local template and fill in the IDs issued by Epic's Build Apps page:

```bash
mkdir -p data
cp config/local.example.toml data/config.toml
```

```toml
[epic]
client_id = "YOUR_PRODUCTION_CLIENT_ID"
non_production_client_id = "YOUR_NON_PRODUCTION_CLIENT_ID"
```

Client IDs are OAuth identifiers rather than secrets, but keeping them in local configuration makes
the setup portable without publishing account-specific configuration. Access tokens are never
written to this file. Refresh tokens, if added later, should use the macOS Keychain or another
dedicated secret store.

## OAuth settings

The exporter uses:

- Standalone authorization code flow
- Public client with PKCE S256
- Redirect URI `https://127.0.0.1:8765/callback`
- Scopes `openid fhirUser launch/patient patient/*.rs`
- No `offline_access` and no client secret

Epic's app registration is a static client record. Dynamic client registration/UDAP is not needed
for this direct patient-facing route.

The requested wildcard is constrained by the APIs selected on the Epic app page and by the scopes
the server grants. The exporter parses the granted scopes and only searches authorized resource
types. Category query filters in the granted scopes are replayed as separate searches so restricted
sub-resources are handled consistently.

## Local HTTPS callback

`mkcert` creates a locally trusted certificate for the loopback redirect:

```bash
brew install mkcert
uv run fhir-extractor tls-setup --install-ca
```

`--install-ca` is the explicit step that adds mkcert's local CA to the Mac trust store. The
certificate and key are written under `data/tls/`. If you registered `https://localhost:8765/callback`
instead of the default, pass `--redirect-uri https://localhost:8765/callback` to `export` or
`sandbox-login`.

## Common options

```bash
# Full export from a configured organization.
uv run fhir-extractor export --organization uw-medicine

# Limit a test run to selected resource types.
uv run fhir-extractor export \
  --organization optum-care-washington \
  --resource-type Patient \
  --resource-type Observation

# Export synthetic sandbox data.
uv run fhir-extractor export --sandbox --data-dir scratch/sandbox-data

# Write notes into an Obsidian vault.
uv run fhir-extractor export \
  --organization uw-medicine \
  --output-dir /path/to/vault/FHIR

# Print the authorization URL instead of opening a browser.
uv run fhir-extractor export --organization uw-medicine --no-browser

# Re-render an existing export without network access.
uv run fhir-extractor render data/exports/<export-id>
```

Use `--data-dir` to choose a different raw-output root. `--source-json/--no-source-json` controls the
collapsed JSON section in notes.
