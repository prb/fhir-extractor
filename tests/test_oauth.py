from __future__ import annotations

import base64
import hashlib
import threading
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from fhir_extractor.oauth import (
    LoopbackCallbackServer,
    OAuthError,
    SmartConfiguration,
    TokenSet,
    build_authorization_url,
    discover_smart_configuration,
    exchange_authorization_code,
    generate_pkce_pair,
    read_patient,
)


def test_pkce_pair_uses_s256() -> None:
    pair = generate_pkce_pair()

    assert 43 <= len(pair.verifier) <= 128
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert pair.challenge == expected


def test_authorization_url_is_read_only_and_has_pkce() -> None:
    pair = generate_pkce_pair()
    url = build_authorization_url(
        smart_configuration=SmartConfiguration(
            authorization_endpoint="https://example.test/oauth2/authorize",
            token_endpoint="https://example.test/oauth2/token",
            capabilities=(),
        ),
        fhir_base_url="https://example.test/fhir/R4/",
        client_id="client-id",
        redirect_uri="https://127.0.0.1:8765/callback",
        scope="openid fhirUser launch/patient patient/*.rs",
        state="state-value",
        pkce=pair,
    )

    parameters = parse_qs(urlsplit(url).query)
    assert parameters["response_type"] == ["code"]
    assert parameters["client_id"] == ["client-id"]
    assert parameters["redirect_uri"] == ["https://127.0.0.1:8765/callback"]
    assert parameters["scope"] == ["openid fhirUser launch/patient patient/*.rs"]
    assert parameters["state"] == ["state-value"]
    assert parameters["code_challenge"] == [pair.challenge]
    assert parameters["code_challenge_method"] == ["S256"]
    assert parameters["aud"] == ["https://example.test/fhir/R4/"]
    assert "offline_access" not in parameters["scope"][0]


def test_discover_smart_configuration_requests_json() -> None:
    seen_accept: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_accept.append(request.headers["Accept"])
        return httpx.Response(
            200,
            json={
                "authorization_endpoint": "https://example.test/oauth2/authorize",
                "token_endpoint": "https://example.test/oauth2/token",
                "capabilities": ["launch-standalone", "client-public"],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        configuration = discover_smart_configuration("https://example.test/fhir/R4/", client=client)

    assert seen_accept == ["application/json"]
    assert configuration.authorization_endpoint == "https://example.test/oauth2/authorize"
    assert configuration.token_endpoint == "https://example.test/oauth2/token"
    assert configuration.capabilities == ("launch-standalone", "client-public")


def test_exchange_authorization_code_uses_pkce_verifier() -> None:
    seen_fields: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_fields.update(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": "secret-access-token",
                "token_type": "Bearer",
                "expires_in": "3600",
                "scope": "patient/*.rs",
                "patient": "patient-1",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tokens = exchange_authorization_code(
            token_endpoint="https://example.test/oauth2/token",
            client_id="client-id",
            redirect_uri="https://127.0.0.1:8765/callback",
            code="authorization-code",
            code_verifier="verifier",
            client=client,
        )

    assert seen_fields["grant_type"] == ["authorization_code"]
    assert seen_fields["code"] == ["authorization-code"]
    assert seen_fields["client_id"] == ["client-id"]
    assert seen_fields["code_verifier"] == ["verifier"]
    assert tokens.authorization_header() == "Bearer secret-access-token"
    assert tokens.expires_in == 3600
    assert tokens.patient == "patient-1"
    assert "secret-access-token" not in repr(tokens)


def test_exchange_authorization_code_surfaces_oauth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "Code expired"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(OAuthError, match="invalid_grant: Code expired"),
    ):
        exchange_authorization_code(
            token_endpoint="https://example.test/oauth2/token",
            client_id="client-id",
            redirect_uri="https://127.0.0.1:8765/callback",
            code="bad-code",
            code_verifier="verifier",
            client=client,
        )


def test_read_patient_uses_bearer_token() -> None:
    seen_authorization: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_authorization.append(request.headers["Authorization"])
        assert request.url.path == "/fhir/R4/Patient/patient-1"
        return httpx.Response(
            200,
            json={"resourceType": "Patient", "id": "patient-1"},
            headers={"Content-Type": "application/fhir+json"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tokens = TokenSet(
            access_token="token",
            token_type="Bearer",
            expires_in=3600,
            scope="patient/*.rs",
            patient="patient-1",
        )
        patient = read_patient("https://example.test/fhir/R4/", "patient-1", tokens, client=client)

    assert seen_authorization == ["Bearer token"]
    assert patient["resourceType"] == "Patient"


def test_loopback_callback_receives_code() -> None:
    server = LoopbackCallbackServer(
        redirect_uri="http://127.0.0.1:0/callback",
        expected_state="expected-state",
        ssl_context=None,
        timeout_seconds=2,
        allow_http=True,
    )
    result: list[str] = []
    errors: list[str] = []

    def wait() -> None:
        try:
            result.append(server.wait_for_code())
        except OAuthError as error:
            errors.append(str(error))

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.port}/callback",
            params={"code": "test-code", "state": "expected-state"},
            timeout=2,
        )
        thread.join(timeout=3)
    finally:
        server.close()

    assert response.status_code == 200
    assert "Authorization complete" in response.text
    assert result == ["test-code"]
    assert errors == []


def test_loopback_callback_rejects_state_mismatch() -> None:
    server = LoopbackCallbackServer(
        redirect_uri="http://127.0.0.1:0/callback",
        expected_state="expected-state",
        ssl_context=None,
        timeout_seconds=2,
        allow_http=True,
    )
    errors: list[str] = []

    def wait() -> None:
        try:
            server.wait_for_code()
        except OAuthError as error:
            errors.append(str(error))

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.port}/callback",
            params={"code": "test-code", "state": "wrong-state"},
            timeout=2,
        )
        thread.join(timeout=3)
    finally:
        server.close()

    assert response.status_code == 400
    assert "state did not match" in errors[0]
