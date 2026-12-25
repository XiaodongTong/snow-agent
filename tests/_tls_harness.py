"""A private certificate chain and loopback TLS origins for the TLS tests.

Stands in for a managed network or an untrusted endpoint: a root that is in
no system store, and the leaf for 127.0.0.1 that it signed. The origin serves
an HTTP handler over that leaf, so the real ``httpx2`` transport and SDK
clients run their own handshake against it while nothing leaves the machine.

``remove_system_store`` narrows the seams of ``core/tls_trust`` to a machine
that has no system CA bundle at all, such as a Linux container without
``ca-certificates``. The anchors must be real CA certificates with
``basicConstraints=CA:TRUE``: macOS evaluates trust with the system store and
only accepts the CA certificates a context reports, and OpenSSL does not count
a self-signed leaf without that constraint as a CA. The leaf needs
``extendedKeyUsage=serverAuth`` or macOS rejects it as not allowed for the
use.
"""

from __future__ import annotations

import os
import ssl
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path

LEAF_EXTENSIONS = (
    "basicConstraints=CA:FALSE\n"
    "keyUsage=digitalSignature,keyEncipherment\n"
    "extendedKeyUsage=serverAuth\n"
    "subjectAltName=IP:127.0.0.1\n"
)


@dataclass(frozen=True)
class Chain:
    """A private root CA and the leaf for 127.0.0.1 that it signed."""

    root: Path
    leaf: Path
    leaf_key: Path


def _openssl(*args: str) -> str:
    return subprocess.run(
        ["openssl", *args], check=True, capture_output=True, text=True
    ).stdout


def make_chain(directory: Path) -> Chain:
    """A private root, and the leaf for 127.0.0.1 that it signed."""
    directory.mkdir(parents=True, exist_ok=True)
    root = directory / "root.pem"
    root_key = directory / "root-key.pem"
    request = directory / "leaf.csr"
    extensions = directory / "leaf.ext"
    leaf = directory / "leaf.pem"
    leaf_key = directory / "leaf-key.pem"
    _openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(root_key), "-out", str(root),
        "-subj", "/CN=corp-root", "-addext", "basicConstraints=critical,CA:TRUE",
    )
    _openssl(
        "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(leaf_key), "-out", str(request), "-subj", "/CN=127.0.0.1",
    )
    extensions.write_text(LEAF_EXTENSIONS)
    _openssl(
        "x509", "-req", "-in", str(request), "-CA", str(root), "-CAkey", str(root_key),
        "-CAcreateserial", "-out", str(leaf), "-days", "1", "-extfile", str(extensions),
    )
    return Chain(root, leaf, leaf_key)


def hashed_dir(capath: Path, *certificates: Path) -> None:
    """Lay certificates out the way OpenSSL's hash directories store them."""
    capath.mkdir(parents=True, exist_ok=True)
    for index, certificate in enumerate(certificates):
        digest = _openssl("x509", "-in", str(certificate), "-noout", "-subject_hash").strip()
        (capath / f"{digest}.{index}").write_bytes(certificate.read_bytes())


def speak_tls(server: ThreadingHTTPServer, chain: Chain) -> None:
    """Make ``server`` present the chain's leaf before it starts serving."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain.leaf, chain.leaf_key)
    server.socket = context.wrap_socket(server.socket, server_side=True)


@contextmanager
def tls_loopback(handler, chain: Chain) -> Iterator[str]:
    """Serve ``handler`` over TLS as the chain's leaf; yield its ``https`` origin."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    speak_tls(server, chain)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def remove_system_store(monkeypatch, tmp_path: Path) -> None:
    """Leave ``trusted_context`` no system root and no installer CA bundle."""
    from snow_agent.core import tls_trust

    absent = tmp_path / "no-system-store"
    monkeypatch.setattr(tls_trust, "_SYSTEM_STORE_PLATFORMS", ())
    monkeypatch.setattr(tls_trust, "_CA_FILE_CANDIDATES", ())
    # The variables shadow OpenSSL's compiled-in paths, which stay untouched.
    monkeypatch.setenv("SSL_CERT_FILE", str(absent / "cert.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(absent / "certs"))
    for name in ("PIP_CERT", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
