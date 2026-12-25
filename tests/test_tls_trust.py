"""TLS trust of Snow's HTTPS calls: the system store, configured CA bundles and bundled roots."""

from __future__ import annotations

import os
import platform
import re
import ssl
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import certifi
import httpx2
import pytest
import truststore

from _tls_harness import hashed_dir, make_chain, remove_system_store, tls_loopback
from snow_agent.core import tls_trust

_BUNDLE_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n", re.S)


@pytest.fixture(autouse=True)
def _no_installer_bundles(monkeypatch: pytest.MonkeyPatch) -> None:
    """The machine's own pip and OpenSSL settings add no trust to these contexts."""
    for name in tls_trust._BUNDLE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)


def _der(certificates: Path) -> bytes:
    return ssl.PEM_cert_to_DER_cert(certificates.read_text())


def _ders(context: ssl.SSLContext) -> set[bytes]:
    return set(context.get_ca_certs(binary_form=True))


def _bundled_ders() -> set[bytes]:
    bundle = Path(certifi.where()).read_text()
    return {ssl.PEM_cert_to_DER_cert(block) for block in _BUNDLE_CERTIFICATE.findall(bundle)}


def _openssl_context() -> ssl.SSLContext:
    context = tls_trust.trusted_context()
    assert type(context) is ssl.SSLContext
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    return context


def test_trusted_context_uses_the_system_store_and_keeps_verifying() -> None:
    context = tls_trust.trusted_context()
    native = platform.system() in tls_trust._SYSTEM_STORE_PLATFORMS
    assert isinstance(context, truststore.SSLContext if native else ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_trusted_context_falls_back_to_openssl_without_truststore(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "truststore", None)
    context = tls_trust.trusted_context()
    assert type(context) is ssl.SSLContext
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_trusted_context_loads_configured_bundles_and_skips_broken_ones(
    monkeypatch, tmp_path: Path
) -> None:
    # get_ca_certs() exists on the plain context only.
    monkeypatch.setitem(sys.modules, "truststore", None)
    first = make_chain(tmp_path / "one").root
    second = make_chain(tmp_path / "two").root
    missing = tmp_path / "missing.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(missing))
    monkeypatch.setenv("PIP_CERT", str(first))
    monkeypatch.setenv("CURL_CA_BUNDLE", str(second))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(second))
    context = tls_trust.trusted_context()
    assert {_der(first), _der(second)} <= _ders(context)
    assert tls_trust._ca_locations() == [
        {"cafile": str(missing)},
        {"cafile": str(first)},
        {"cafile": str(second)},
    ]


def test_without_a_system_store_the_bundled_roots_are_trusted(monkeypatch, tmp_path: Path) -> None:
    remove_system_store(monkeypatch, tmp_path)
    assert _ders(_openssl_context()) == _bundled_ders()


def test_an_empty_system_bundle_is_replaced_by_the_bundled_roots(
    monkeypatch, tmp_path: Path
) -> None:
    remove_system_store(monkeypatch, tmp_path)
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty = empty_dir / "cert.pem"
    empty.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", str(empty))
    monkeypatch.setenv("SSL_CERT_DIR", str(empty_dir))
    assert _ders(_openssl_context()) == _bundled_ders()


def test_a_bundle_outside_the_default_paths_is_the_system_store(
    monkeypatch, tmp_path: Path
) -> None:
    remove_system_store(monkeypatch, tmp_path)
    root = make_chain(tmp_path / "chain").root
    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_bytes(root.read_bytes())
    monkeypatch.setattr(tls_trust, "_CA_FILE_CANDIDATES", (str(bundle),))
    # The distribution's bundle stands in for the system store; the bundled
    # roots are not added on top of it.
    assert _ders(_openssl_context()) == {_der(root)}


def test_a_configured_bundle_stays_authoritative_without_a_system_store(
    monkeypatch, tmp_path: Path
) -> None:
    remove_system_store(monkeypatch, tmp_path)
    root = make_chain(tmp_path / "chain").root
    monkeypatch.setenv("SSL_CERT_FILE", str(root))
    # An operator's own bundle names all the roots they mean to trust.
    assert _ders(_openssl_context()) == {_der(root)}


def test_a_hash_directory_is_a_system_store_and_completes_the_handshake(
    monkeypatch, tmp_path: Path
) -> None:
    remove_system_store(monkeypatch, tmp_path)
    chain = make_chain(tmp_path / "chain")
    capath = tmp_path / "certs"
    hashed_dir(capath, chain.root)
    monkeypatch.setenv("SSL_CERT_DIR", str(capath))
    context = _openssl_context()

    # A hash directory is consulted per chain, so nothing sits in the store
    # beforehand; the fallback must not read that as an empty system store.
    assert _ders(context) == set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    with tls_loopback(Handler, chain) as origin:
        assert httpx2.get(origin, verify=context).status_code == 200


def test_openssl_is_used_where_truststore_has_no_native_store(monkeypatch) -> None:
    monkeypatch.setattr(tls_trust, "_SYSTEM_STORE_PLATFORMS", ())
    assert type(tls_trust.trusted_context()) is ssl.SSLContext
