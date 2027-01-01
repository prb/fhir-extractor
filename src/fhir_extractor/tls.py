"""Locally trusted TLS certificates for native OAuth loopback redirects."""

from __future__ import annotations

import shutil
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CERT_FILE = Path("data/tls/fhir-extractor.crt")
DEFAULT_KEY_FILE = Path("data/tls/fhir-extractor.key")
DEFAULT_TLS_HOSTNAMES = ("127.0.0.1", "localhost")


class TlsError(RuntimeError):
    """Raised when a local TLS certificate cannot be prepared."""


@dataclass(frozen=True, slots=True)
class TlsCertificate:
    cert_file: Path
    key_file: Path

    def ssl_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(certfile=self.cert_file, keyfile=self.key_file)
        except (OSError, ssl.SSLError) as error:
            raise TlsError("Could not load the local TLS certificate and private key.") from error
        return context


def ensure_tls_certificate(
    cert_file: Path = DEFAULT_CERT_FILE,
    key_file: Path = DEFAULT_KEY_FILE,
) -> TlsCertificate:
    """Create a loopback certificate with mkcert if it does not already exist."""

    certificate = TlsCertificate(cert_file=cert_file, key_file=key_file)
    if cert_file.is_file() and key_file.is_file():
        return certificate
    if cert_file.exists() != key_file.exists():
        raise TlsError(
            "Only one of the TLS certificate files exists. Remove the incomplete pair "
            f"and rerun: {cert_file}, {key_file}"
        )

    mkcert = _mkcert_executable()
    cert_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [
                mkcert,
                "-cert-file",
                str(cert_file),
                "-key-file",
                str(key_file),
                *DEFAULT_TLS_HOSTNAMES,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TlsError(
            "mkcert could not create the loopback certificate. "
            "Run `mkcert -install` and then retry."
        ) from error
    if not cert_file.is_file() or not key_file.is_file():
        raise TlsError("mkcert completed without creating the expected certificate files.")
    return certificate


def install_mkcert_ca() -> None:
    """Install mkcert's local CA after an explicit user request."""

    mkcert = _mkcert_executable()
    try:
        subprocess.run([mkcert, "-install"], check=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        raise TlsError("mkcert could not install its local certificate authority.") from error


def _mkcert_executable() -> str:
    mkcert = shutil.which("mkcert")
    if mkcert is None:
        raise TlsError(
            "mkcert is not installed. Install it with `brew install mkcert`, "
            "then run `fhir-extractor tls-setup --install-ca`."
        )
    return mkcert
