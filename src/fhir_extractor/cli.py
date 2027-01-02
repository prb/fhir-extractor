"""Command-line interface for local FHIR imports and Markdown rendering."""

from __future__ import annotations

import shutil
import tempfile
from datetime import date
from pathlib import Path
from typing import Annotated

import typer

from fhir_extractor.config import (
    ConfigError,
    load_epic_app_config,
    load_organizations,
)
from fhir_extractor.labs import (
    LabError,
    LabQuery,
    extract_lab_results,
    lab_summary_filename,
    load_lab_source_records,
    render_lab_jsonl,
    render_lab_markdown,
    write_lab_output,
)
from fhir_extractor.live_export import FhirClient, FhirError, export_patient_data
from fhir_extractor.oauth import (
    DEFAULT_READ_SCOPES,
    DEFAULT_REDIRECT_URI,
    SANDBOX_FHIR_BASE_URL,
    OAuthError,
    authorize,
    read_patient,
)
from fhir_extractor.records import RecordError
from fhir_extractor.render import RenderResult, render_export
from fhir_extractor.storage import (
    ExportResult,
    create_export,
    find_latest_export,
    list_exports,
)
from fhir_extractor.tls import (
    DEFAULT_CERT_FILE,
    DEFAULT_KEY_FILE,
    TlsError,
    ensure_tls_certificate,
    install_mkcert_ca,
)

app = typer.Typer(
    name="fhir-extractor",
    help="Export FHIR records and render them as local, Obsidian-friendly Markdown.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


@app.command("import")
def import_records(
    source: Annotated[
        Path,
        typer.Argument(
            help="FHIR NDJSON/JSON file or a directory containing an export.",
            exists=True,
            file_okay=True,
            dir_okay=True,
            readable=True,
            resolve_path=True,
        ),
    ],
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Root directory for raw exports and rendered notes."),
    ] = Path("data"),
    source_name: Annotated[
        str,
        typer.Option("--source-name", help="Human-readable source name stored in note properties."),
    ] = "MyChart",
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir", help="Markdown output directory; defaults to DATA_DIR/markdown."
        ),
    ] = None,
    render: Annotated[
        bool,
        typer.Option("--render/--no-render", help="Render Markdown immediately after importing."),
    ] = True,
    include_source_json: Annotated[
        bool,
        typer.Option(
            "--source-json/--no-source-json",
            help="Include the complete resource JSON in a collapsed section of each note.",
        ),
    ] = True,
) -> None:
    """Import a local FHIR export into the immutable raw archive."""

    if not source_name.strip():
        raise typer.BadParameter("Source name cannot be empty.", param_hint="--source-name")
    try:
        result = create_export(source=source, data_dir=data_dir, source_name=source_name.strip())
        _print_export_summary(result)
        if render:
            render_result = render_export(
                export_dir=result.export_dir,
                output_dir=output_dir or data_dir / "markdown",
                include_source_json=include_source_json,
            )
            _print_render_summary(render_result)
    except (OSError, RecordError) as error:
        _fail(str(error))


@app.command("render")
def render_records(
    export_dir: Annotated[
        Path | None,
        typer.Argument(
            help="Raw export directory; defaults to the latest export in DATA_DIR.",
            exists=True,
            file_okay=False,
            dir_okay=True,
            readable=True,
            resolve_path=True,
        ),
    ] = None,
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Root directory containing raw exports."),
    ] = Path("data"),
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir", help="Markdown output directory; defaults to DATA_DIR/markdown."
        ),
    ] = None,
    include_source_json: Annotated[
        bool,
        typer.Option(
            "--source-json/--no-source-json",
            help="Include the complete resource JSON in a collapsed section of each note.",
        ),
    ] = True,
) -> None:
    """Render an existing raw export without contacting the source system."""

    try:
        resolved_export = export_dir or find_latest_export(data_dir)
        result = render_export(
            export_dir=resolved_export,
            output_dir=output_dir or data_dir / "markdown",
            include_source_json=include_source_json,
        )
        _print_render_summary(result)
    except (OSError, RecordError) as error:
        _fail(str(error))


@app.command("labs")
def lab_summary(
    start: Annotated[
        str,
        typer.Option("--from", help="Start date (YYYY-MM-DD), inclusive."),
    ],
    end: Annotated[
        str,
        typer.Option("--to", help="End date (YYYY-MM-DD), inclusive."),
    ],
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Root directory containing raw exports."),
    ] = Path("data"),
    export_dirs: Annotated[
        list[Path] | None,
        typer.Option(
            "--export-dir",
            help="Limit to a specific raw export; repeat for multiple exports.",
        ),
    ] = None,
    measurements: Annotated[
        list[str] | None,
        typer.Option(
            "--measurement",
            "-m",
            help=(
                "LOINC code, system|code, or exact measurement name; "
                "repeat for multiple measurements."
            ),
        ),
    ] = None,
    sources: Annotated[
        list[str] | None,
        typer.Option("--source", help="Limit to a source organization name; repeatable."),
    ] = None,
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir",
            help="Directory for the lab summary; defaults to DATA_DIR/labs.",
        ),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: markdown or jsonl."),
    ] = "markdown",
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing summary with different content."),
    ] = False,
) -> None:
    """Summarize laboratory measurements over an inclusive date range."""

    start_date = _parse_date_option(start, "--from")
    end_date = _parse_date_option(end, "--to")
    if end_date < start_date:
        raise typer.BadParameter("End date must be on or after start date.", param_hint="--to")
    format_name = output_format.casefold()
    if format_name == "md":
        format_name = "markdown"
    if format_name not in {"markdown", "jsonl"}:
        raise typer.BadParameter("Choose markdown or jsonl.", param_hint="--format")

    try:
        exports = export_dirs if export_dirs else list_exports(data_dir)
        if not exports:
            raise LabError(f"No exports found in: {data_dir / 'exports'}")
        query = LabQuery(
            start_date=start_date,
            end_date=end_date,
            measurements=tuple(measurements or ()),
            sources=tuple(sources or ()),
        )
        summary = extract_lab_results(load_lab_source_records(exports), query)
        if format_name == "markdown":
            content = render_lab_markdown(summary)
            extension = "md"
        else:
            content = render_lab_jsonl(summary)
            extension = "jsonl"
        output_path = (output_dir or data_dir / "labs") / lab_summary_filename(query, extension)
        written = write_lab_output(output_path, content, force=force)
    except (LabError, OSError, RecordError) as error:
        _fail(str(error))

    typer.echo(f"Lab results: {len(summary.results)}")
    typer.echo(f"{'Output' if written else 'Unchanged'}: {output_path}")
    _print_warnings(summary.warnings)


@app.command("export")
def export_records(
    organization: Annotated[
        str | None,
        typer.Option(
            "--organization",
            "-o",
            help="Organization key from config/organizations.toml.",
        ),
    ] = None,
    sandbox: Annotated[
        bool,
        typer.Option("--sandbox", help="Export synthetic data from Epic's sandbox instead."),
    ] = False,
    config_path: Annotated[
        Path,
        typer.Option("--config", help="Gitignored local config containing Epic client IDs."),
    ] = Path("data/config.toml"),
    organizations_path: Annotated[
        Path,
        typer.Option(
            "--organizations-config",
            help="Public organization endpoint configuration.",
        ),
    ] = Path("config/organizations.toml"),
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Root directory for raw exports and rendered notes."),
    ] = Path("data"),
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir", help="Markdown output directory; defaults to DATA_DIR/markdown."
        ),
    ] = None,
    redirect_uri: Annotated[
        str,
        typer.Option("--redirect-uri", help="Registered loopback HTTPS redirect URI."),
    ] = DEFAULT_REDIRECT_URI,
    scope: Annotated[
        str,
        typer.Option("--scope", help="SMART scopes to request; offline_access is not included."),
    ] = DEFAULT_READ_SCOPES,
    cert_file: Annotated[
        Path,
        typer.Option("--cert-file", help="Loopback certificate path."),
    ] = DEFAULT_CERT_FILE,
    key_file: Annotated[
        Path,
        typer.Option("--key-file", help="Loopback private key path."),
    ] = DEFAULT_KEY_FILE,
    timeout_seconds: Annotated[
        int,
        typer.Option("--timeout", min=30, max=900, help="Seconds to wait for the callback."),
    ] = 300,
    open_browser: Annotated[
        bool,
        typer.Option("--browser/--no-browser", help="Open the authorization URL automatically."),
    ] = True,
    resource_types: Annotated[
        list[str] | None,
        typer.Option(
            "--resource-type",
            help="Limit export to a resource type; repeat for multiple types.",
        ),
    ] = None,
    render: Annotated[
        bool,
        typer.Option("--render/--no-render", help="Render Markdown after the export."),
    ] = True,
    include_source_json: Annotated[
        bool,
        typer.Option(
            "--source-json/--no-source-json",
            help="Include resource JSON in collapsed note sections.",
        ),
    ] = True,
) -> None:
    """Authenticate and export a patient compartment from MyChart."""

    try:
        app_config = load_epic_app_config(config_path)
        if sandbox:
            if organization is not None:
                raise ConfigError("--organization cannot be combined with --sandbox")
            fhir_base_url = SANDBOX_FHIR_BASE_URL
            client_id = app_config.non_production_client_id
            source_name = "Epic Sandbox"
        else:
            if organization is None:
                raise ConfigError("--organization is required unless --sandbox is used")
            organizations = load_organizations(organizations_path)
            if organization not in organizations:
                available = ", ".join(organizations)
                raise ConfigError(f"Unknown organization {organization!r}. Available: {available}")
            selected_organization = organizations[organization]
            fhir_base_url = selected_organization.fhir_base_url
            client_id = app_config.client_id
            source_name = selected_organization.name

        certificate = ensure_tls_certificate(cert_file=cert_file, key_file=key_file)
        typer.echo(f"Authenticating to {source_name}...")
        authorization = authorize(
            fhir_base_url=fhir_base_url,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            tls_certificate=certificate,
            timeout_seconds=timeout_seconds,
            open_browser=open_browser,
            on_authorization_url=lambda url: typer.echo(
                "If the browser does not open, visit this URL:\n" + url
            ),
        )
        tokens = authorization.tokens
        if tokens.patient is None:
            raise OAuthError("No patient context was returned by the authorization server.")

        data_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".tmp-live-", dir=data_dir))
        try:
            with FhirClient(fhir_base_url, tokens.access_token) as client:
                live_result = export_patient_data(
                    client=client,
                    patient_id=tokens.patient,
                    scope=tokens.scope or scope,
                    staging_dir=staging_dir,
                    resource_types=resource_types,
                )
            export_result = create_export(
                source=staging_dir,
                data_dir=data_dir,
                source_name=source_name,
                source_kind="smart-on-fhir",
                extra_warnings=list(live_result.warnings),
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        _print_export_summary(export_result)
        if render:
            render_result = render_export(
                export_dir=export_result.export_dir,
                output_dir=output_dir or data_dir / "markdown",
                include_source_json=include_source_json,
            )
            _print_render_summary(render_result)
    except (
        ConfigError,
        FhirError,
        OAuthError,
        OSError,
        RecordError,
        TlsError,
    ) as error:
        _fail(str(error))


@app.command("tls-setup")
def tls_setup(
    install_ca: Annotated[
        bool,
        typer.Option(
            "--install-ca",
            help="Also install mkcert's local certificate authority into this Mac's trust store.",
        ),
    ] = False,
    cert_file: Annotated[
        Path,
        typer.Option("--cert-file", help="Loopback certificate path."),
    ] = DEFAULT_CERT_FILE,
    key_file: Annotated[
        Path,
        typer.Option("--key-file", help="Loopback private key path."),
    ] = DEFAULT_KEY_FILE,
) -> None:
    """Prepare the local HTTPS certificate used for OAuth callbacks."""

    try:
        if install_ca:
            install_mkcert_ca()
        certificate = ensure_tls_certificate(cert_file=cert_file, key_file=key_file)
        typer.echo(f"TLS certificate: {certificate.cert_file}")
        typer.echo(f"Private key: {certificate.key_file}")
    except TlsError as error:
        _fail(str(error))


@app.command("sandbox-login")
def sandbox_login(
    config_path: Annotated[
        Path,
        typer.Option("--config", help="Gitignored local config containing Epic client IDs."),
    ] = Path("data/config.toml"),
    fhir_base_url: Annotated[
        str,
        typer.Option("--fhir-base-url", help="FHIR R4 base URL to test."),
    ] = SANDBOX_FHIR_BASE_URL,
    redirect_uri: Annotated[
        str,
        typer.Option("--redirect-uri", help="Registered loopback HTTPS redirect URI."),
    ] = DEFAULT_REDIRECT_URI,
    scope: Annotated[
        str,
        typer.Option("--scope", help="SMART scopes to request; offline_access is not included."),
    ] = DEFAULT_READ_SCOPES,
    cert_file: Annotated[
        Path,
        typer.Option("--cert-file", help="Loopback certificate path."),
    ] = DEFAULT_CERT_FILE,
    key_file: Annotated[
        Path,
        typer.Option("--key-file", help="Loopback private key path."),
    ] = DEFAULT_KEY_FILE,
    timeout_seconds: Annotated[
        int,
        typer.Option("--timeout", min=30, max=900, help="Seconds to wait for the callback."),
    ] = 300,
    open_browser: Annotated[
        bool,
        typer.Option("--browser/--no-browser", help="Open the authorization URL automatically."),
    ] = True,
) -> None:
    """Test standalone OAuth and a Patient read against Epic's sandbox."""

    try:
        app_config = load_epic_app_config(config_path)
        certificate = ensure_tls_certificate(cert_file=cert_file, key_file=key_file)
        typer.echo("Starting the loopback HTTPS listener...")
        result = authorize(
            fhir_base_url=fhir_base_url,
            client_id=app_config.non_production_client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            tls_certificate=certificate,
            timeout_seconds=timeout_seconds,
            open_browser=open_browser,
            on_authorization_url=lambda url: typer.echo(
                "If the browser does not open, visit this URL:\n" + url
            ),
        )
        tokens = result.tokens
        typer.echo("Sandbox authorization succeeded.")
        if tokens.scope:
            scope_count = len(tokens.scope.split())
            typer.echo(f"Granted scopes: {scope_count} (read/search, no offline access)")
        if tokens.expires_in is not None:
            typer.echo(f"Access token lifetime: {tokens.expires_in} seconds")
        if tokens.patient is None:
            typer.secho(
                "Warning: no patient context was returned; Patient read was skipped.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            return
        patient = read_patient(fhir_base_url, tokens.patient, tokens)
        patient_id = patient.get("id")
        typer.echo(f"Verified Patient.read: Patient/{patient_id}")
    except (ConfigError, OAuthError, OSError, TlsError) as error:
        _fail(str(error))


@app.command("version")
def version() -> None:
    """Print the installed version."""

    from fhir_extractor import __version__

    typer.echo(__version__)


def _parse_date_option(value: str, option_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter("Use YYYY-MM-DD.", param_hint=option_name) from None


def _print_export_summary(result: ExportResult) -> None:
    typer.echo(f"Raw export: {result.export_dir}")
    typer.echo(f"Resources: {result.resource_total}")
    for resource_type, count in result.resource_counts.items():
        typer.echo(f"  {resource_type}: {count}")
    _print_warnings(result.warnings)


def _print_render_summary(result: RenderResult) -> None:
    typer.echo(f"Markdown notes: {len(result.markdown_files)}")
    typer.echo(f"Attachments: {len(result.attachment_files)}")
    typer.echo(f"Output: {result.output_dir}")
    _print_warnings(result.warnings)


def _print_warnings(warnings: tuple[str, ...]) -> None:
    for warning in warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW, err=True)


def _fail(message: str) -> None:
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
