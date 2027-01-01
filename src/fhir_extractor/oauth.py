"""SMART on FHIR standalone authorization for a native CLI."""

from __future__ import annotations

import base64
import hashlib
import html
import secrets
import ssl
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import cast
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from fhir_extractor.records import JsonObject
from fhir_extractor.tls import TlsCertificate

SANDBOX_FHIR_BASE_URL = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4/"
DEFAULT_REDIRECT_URI = "https://127.0.0.1:8765/callback"
DEFAULT_READ_SCOPES = "openid fhirUser launch/patient patient/*.rs"


class OAuthError(RuntimeError):
    """Raised when SMART discovery, authorization, or token exchange fails."""


@dataclass(frozen=True, slots=True)
class SmartConfiguration:
    authorization_endpoint: str
    token_endpoint: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PkcePair:
    verifier: str
    challenge: str


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: str = field(repr=False)
    token_type: str
    expires_in: int | None
    scope: str | None
    patient: str | None

    def authorization_header(self) -> str:
        return f"{self.token_type} {self.access_token}"


@dataclass(frozen=True, slots=True)
class AuthorizationResult:
    tokens: TokenSet
    smart_configuration: SmartConfiguration


def generate_pkce_pair() -> PkcePair:
    verifier = _base64url(secrets.token_bytes(64))
    challenge = _base64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return PkcePair(verifier=verifier, challenge=challenge)


def generate_state() -> str:
    return _base64url(secrets.token_bytes(32))


def discover_smart_configuration(
    fhir_base_url: str,
    client: httpx.Client | None = None,
) -> SmartConfiguration:
    """Read the FHIR server's SMART OAuth metadata."""

    url = f"{fhir_base_url.rstrip('/')}/.well-known/smart-configuration"
    if client is None:
        with httpx.Client(timeout=30.0) as owned_client:
            response = owned_client.get(url, headers={"Accept": "application/json"})
    else:
        response = client.get(url, headers={"Accept": "application/json"})
    _raise_for_oauth_error(response, "SMART discovery")
    payload = _json_object(response, "SMART discovery")
    authorization_endpoint = _required_https_endpoint(payload, "authorization_endpoint")
    token_endpoint = _required_https_endpoint(payload, "token_endpoint")
    raw_capabilities = payload.get("capabilities", [])
    capabilities = (
        tuple(item for item in raw_capabilities if isinstance(item, str))
        if isinstance(raw_capabilities, list)
        else ()
    )
    return SmartConfiguration(
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        capabilities=capabilities,
    )


def build_authorization_url(
    smart_configuration: SmartConfiguration,
    fhir_base_url: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    state: str,
    pkce: PkcePair,
) -> str:
    """Build a standalone launch authorization request."""

    parameters = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "code_challenge": pkce.challenge,
        "code_challenge_method": "S256",
        "aud": fhir_base_url,
    }
    separator = "&" if urlsplit(smart_configuration.authorization_endpoint).query else "?"
    return f"{smart_configuration.authorization_endpoint}{separator}{urlencode(parameters)}"


def exchange_authorization_code(
    token_endpoint: str,
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
    client: httpx.Client | None = None,
) -> TokenSet:
    """Exchange an authorization code without a client secret."""

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client is None:
        with httpx.Client(timeout=30.0) as owned_client:
            response = owned_client.post(
                token_endpoint,
                data=data,
                headers={"Accept": "application/json"},
            )
    else:
        response = client.post(
            token_endpoint,
            data=data,
            headers={"Accept": "application/json"},
        )
    _raise_for_oauth_error(response, "Token exchange")
    payload = _json_object(response, "Token exchange")
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        error = payload.get("error")
        description = payload.get("error_description")
        detail = ": ".join(item for item in (error, description) if isinstance(item, str) and item)
        raise OAuthError(
            f"Token exchange returned no access token{f' ({detail})' if detail else ''}"
        )
    token_type = payload.get("token_type")
    expires_in = _optional_int(payload.get("expires_in"))
    scope = payload.get("scope")
    patient = payload.get("patient")
    return TokenSet(
        access_token=access_token,
        token_type=token_type if isinstance(token_type, str) and token_type else "Bearer",
        expires_in=expires_in,
        scope=scope if isinstance(scope, str) else None,
        patient=patient if isinstance(patient, str) else None,
    )


def read_patient(
    fhir_base_url: str,
    patient_id: str,
    tokens: TokenSet,
    client: httpx.Client | None = None,
) -> JsonObject:
    """Read the authorized Patient resource as a smoke test."""

    url = f"{fhir_base_url.rstrip('/')}/Patient/{quote(patient_id, safe='')}"
    headers = {
        "Accept": "application/fhir+json",
        "Authorization": tokens.authorization_header(),
    }
    if client is None:
        with httpx.Client(timeout=30.0) as owned_client:
            response = owned_client.get(url, headers=headers)
    else:
        response = client.get(url, headers=headers)
    _raise_for_oauth_error(response, "Patient read")
    payload = _json_object(response, "Patient read")
    if payload.get("resourceType") != "Patient":
        raise OAuthError("The smoke-test response was not a Patient resource.")
    return payload


def authorize(
    fhir_base_url: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    tls_certificate: TlsCertificate,
    timeout_seconds: int = 300,
    open_browser: bool = True,
    on_authorization_url: Callable[[str], None] | None = None,
    client: httpx.Client | None = None,
) -> AuthorizationResult:
    """Run standalone authorization and return an in-memory token."""

    smart_configuration = discover_smart_configuration(fhir_base_url, client=client)
    pkce = generate_pkce_pair()
    state = generate_state()
    authorization_url = build_authorization_url(
        smart_configuration=smart_configuration,
        fhir_base_url=fhir_base_url,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state,
        pkce=pkce,
    )
    callback = LoopbackCallbackServer(
        redirect_uri=redirect_uri,
        expected_state=state,
        ssl_context=tls_certificate.ssl_context(),
        timeout_seconds=timeout_seconds,
    )
    try:
        if on_authorization_url is not None and not open_browser:
            on_authorization_url(authorization_url)
        if open_browser:
            opened = webbrowser.open(authorization_url, new=1, autoraise=True)
            if not opened and on_authorization_url is not None:
                on_authorization_url(authorization_url)
        code = callback.wait_for_code()
    finally:
        callback.close()

    tokens = exchange_authorization_code(
        token_endpoint=smart_configuration.token_endpoint,
        client_id=client_id,
        redirect_uri=redirect_uri,
        code=code,
        code_verifier=pkce.verifier,
        client=client,
    )
    return AuthorizationResult(tokens=tokens, smart_configuration=smart_configuration)


class LoopbackCallbackServer:
    """One-shot HTTPS callback listener for a native OAuth redirect."""

    def __init__(
        self,
        redirect_uri: str,
        expected_state: str,
        ssl_context: ssl.SSLContext | None,
        timeout_seconds: int = 300,
        allow_http: bool = False,
    ) -> None:
        parsed = urlsplit(redirect_uri)
        if parsed.scheme != "https" and not (allow_http and parsed.scheme == "http"):
            raise OAuthError("The OAuth redirect URI must use HTTPS.")
        if parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise OAuthError("The OAuth redirect URI must use a loopback host.")
        if parsed.query or parsed.fragment:
            raise OAuthError("The OAuth redirect URI must not contain a query or fragment.")
        self.callback_path = parsed.path or "/"
        self.expected_state = expected_state
        self.timeout_seconds = timeout_seconds
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        try:
            self._server = _CallbackHTTPServer((host, port), _CallbackHandler)
        except OSError as error:
            raise OAuthError(
                f"Could not listen on {host}:{port}. Close the process using that port "
                "or register a different redirect URI."
            ) from error
        self._server.callback_path = self.callback_path
        self._server.expected_state = expected_state
        if ssl_context is not None:
            try:
                self._server.socket = ssl_context.wrap_socket(self._server.socket, server_side=True)
            except (OSError, ssl.SSLError) as error:
                self._server.server_close()
                raise OAuthError("Could not enable TLS on the loopback listener.") from error

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    def wait_for_code(self) -> str:
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            self._server.timeout = max(0.1, deadline - time.monotonic())
            self._server.handle_request()
            if self._server.error is not None:
                raise OAuthError(self._server.error)
            if self._server.result_code is not None:
                return self._server.result_code
        raise OAuthError("Timed out waiting for the browser authorization callback.")

    def close(self) -> None:
        self._server.server_close()


class _CallbackHTTPServer(HTTPServer):
    callback_path: str
    expected_state: str
    result_code: str | None = None
    error: str | None = None


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackHTTPServer

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != self.server.callback_path:
            self._respond(404, "Not found")
            return
        parameters = parse_qs(parsed.query, keep_blank_values=True)
        state = _first_parameter(parameters, "state")
        if state is None or not secrets.compare_digest(state, self.server.expected_state):
            self.server.error = "The OAuth callback state did not match."
            self._respond(400, "Authorization failed", "Invalid OAuth state.")
            return
        error = _first_parameter(parameters, "error")
        if error is not None:
            description = _first_parameter(parameters, "error_description")
            message = f"{error}: {description}" if description else error
            self.server.error = f"Authorization was not completed: {message}"
            self._respond(400, "Authorization failed", message)
            return
        code = _first_parameter(parameters, "code")
        if code is None:
            self.server.error = "The OAuth callback did not include an authorization code."
            self._respond(400, "Authorization failed", "Missing authorization code.")
            return
        self.server.result_code = code
        self._respond(
            200,
            "Authorization complete",
            "You can close this tab and return to fhir-extractor.",
        )

    def log_message(self, format: str, *args: object) -> None:
        return

    def _respond(self, status: int, title: str, detail: str = "") -> None:
        body = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>{html.escape(title)}</title></head>
<body><h1>{html.escape(title)}</h1><p>{html.escape(detail)}</p></body>
</html>
"""
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True


def _first_parameter(parameters: dict[str, list[str]], name: str) -> str | None:
    values = parameters.get(name)
    if not values:
        return None
    return values[0]


def _raise_for_oauth_error(response: httpx.Response, action: str) -> None:
    if response.is_success:
        return
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        description = payload.get("error_description")
        detail = ": ".join(item for item in (error, description) if isinstance(item, str) and item)
    suffix = f": {detail}" if detail else ""
    raise OAuthError(f"{action} failed with HTTP {response.status_code}{suffix}")


def _json_object(response: httpx.Response, action: str) -> JsonObject:
    try:
        payload = response.json()
    except ValueError as error:
        raise OAuthError(f"{action} did not return valid JSON.") from error
    if not isinstance(payload, dict):
        raise OAuthError(f"{action} did not return a JSON object.")
    return cast(JsonObject, payload)


def _required_https_endpoint(payload: JsonObject, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise OAuthError(f"SMART discovery is missing {key}.")
    if urlsplit(value).scheme != "https":
        raise OAuthError(f"SMART discovery returned a non-HTTPS {key}.")
    return value


def _optional_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")
