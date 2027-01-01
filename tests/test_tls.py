from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fhir_extractor.tls import TlsCertificate, TlsError, ensure_tls_certificate


def test_ensure_tls_certificate_reuses_existing_pair(tmp_path: Path) -> None:
    cert_file = tmp_path / "localhost.crt"
    key_file = tmp_path / "localhost.key"
    cert_file.write_text("certificate", encoding="utf-8")
    key_file.write_text("private key", encoding="utf-8")

    certificate = ensure_tls_certificate(cert_file, key_file)

    assert certificate == TlsCertificate(cert_file=cert_file, key_file=key_file)


def test_ensure_tls_certificate_requires_mkcert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)

    with pytest.raises(TlsError, match="mkcert is not installed"):
        ensure_tls_certificate(tmp_path / "localhost.crt", tmp_path / "localhost.key")


def test_tls_certificate_rejects_invalid_files(tmp_path: Path) -> None:
    cert_file = tmp_path / "localhost.crt"
    key_file = tmp_path / "localhost.key"
    cert_file.write_text("not a certificate", encoding="utf-8")
    key_file.write_text("not a key", encoding="utf-8")

    with pytest.raises(TlsError, match="Could not load"):
        TlsCertificate(cert_file, key_file).ssl_context()
