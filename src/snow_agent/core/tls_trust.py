"""TLS trust for the HTTPS calls Snow makes itself.

``snow upgrade`` checks PyPI, and the built-in agent calls its model and web
endpoints, wherever Snow is installed:

- pip (24.2 and later), uv and pipx trust the operating system's certificate
  store, where managed networks put the root certificate of their
  TLS-inspecting proxy. ``ssl.create_default_context()`` reads only OpenSSL's
  default paths and rejects that chain with ``CERTIFICATE_VERIFY_FAILED``, so
  ``pip install --upgrade snow-agent`` works on such a network while Snow's
  own calls fail.
- A Linux container without ``ca-certificates`` has no system store at all:
  OpenSSL's default paths and every conventional bundle file are missing, so
  nothing is trusted and each handshake fails for want of a single root.

``trusted_context`` trusts the system store through ``truststore``, the
library pip uses, or the Mozilla roots shipped with Snow where no system
store exists. It then adds every CA bundle the installers are configured
with, so Snow needs no setting of its own:

- ``SSL_CERT_FILE`` and ``SSL_CERT_DIR``, read by OpenSSL and uv;
- ``PIP_CERT`` and pip's ``cert`` setting in ``pip.conf`` or ``pip.ini``,
  read by pip and pipx;
- ``REQUESTS_CA_BUNDLE`` and ``CURL_CA_BUNDLE``, read by pip through
  requests.

A bundle that is missing or unreadable is skipped and the remaining trust
stays in effect. Certificate and hostname verification are never disabled.
"""

from __future__ import annotations

import configparser
import os
import platform
import re
import ssl
import sys
from pathlib import Path

#: Platforms whose trust store ``truststore`` evaluates natively. Everywhere
#: else it only loads OpenSSL's paths, which this module does itself so that
#: it can tell an empty system store from a populated one.
_SYSTEM_STORE_PLATFORMS = ("Windows", "Darwin")

_BUNDLE_VARIABLES = (
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "PIP_CERT",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)
_PIP_CONFIG_NAMES = ("pip.conf", "pip.ini")
_PIP_CERT_SECTIONS = ("global", "install")
_GLOBAL_PIP_CONFIG_DIRS = (
    Path("/etc/pip"),
    Path("/etc/xdg/pip"),
    Path("/Library/Application Support/pip"),
)

# Where the distributions keep the system roots when OpenSSL's own paths name
# none; the list ``truststore`` searches.
_CA_FILE_CANDIDATES = (
    # Alpine, Arch, Fedora 34-43, OpenWrt, RHEL 9-10, BSD
    "/etc/ssl/cert.pem",
    # Fedora 44+, RHEL 11+
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    # Fedora <= 34, RHEL <= 9, CentOS <= 9
    "/etc/pki/tls/cert.pem",
    # Debian, Ubuntu (requires ca-certificates)
    "/etc/ssl/certs/ca-certificates.crt",
    # SUSE
    "/etc/ssl/ca-bundle.pem",
)
_HASHED_CERT = re.compile(r"[0-9a-fA-F]{8}\.\d")


def trusted_context() -> ssl.SSLContext:
    """TLS client context trusting the system store and configured CA bundles."""
    context = _system_context()
    for location in _ca_locations():
        try:
            context.load_verify_locations(**location)
        except OSError:
            # A missing or malformed bundle withdraws no other trust.
            continue
    return context


def _system_context() -> ssl.SSLContext:
    """Context verified against the operating system's certificate store."""
    try:
        import truststore
    except ImportError:
        pass
    else:
        if platform.system() in _SYSTEM_STORE_PLATFORMS:
            # The platform evaluates trust itself at every handshake.
            return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return _openssl_context()


def _openssl_context() -> ssl.SSLContext:
    """Context with the system roots OpenSSL can reach, else the bundled roots.

    A system store that provides no root at all is replaced by the Mozilla
    roots shipped with Snow: without one trusted root every handshake fails
    the same way, whatever the endpoint presents.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.set_default_verify_paths()
    if not _holds_roots(context):
        for cafile in _CA_FILE_CANDIDATES:
            try:
                context.load_verify_locations(cafile=cafile)
            except OSError:
                continue
            break
    if not _holds_roots(context):
        context.load_verify_locations(cafile=_bundled_roots())
    return context


def _bundled_roots() -> str:
    """The Mozilla roots shipped with Snow."""
    import certifi

    return certifi.where()


def _holds_roots(context: ssl.SSLContext) -> bool:
    """Whether the context has a root to verify a chain against."""
    capath = ssl.get_default_verify_paths().capath
    # A hash directory is searched per chain; its roots never sit in the store.
    if capath and _holds_hashed_certs(capath):
        return True
    return context.cert_store_stats()["x509_ca"] > 0


def _holds_hashed_certs(capath: str) -> bool:
    try:
        names = os.listdir(capath)
    except OSError:
        return False
    return any(_HASHED_CERT.fullmatch(name) for name in names)


def _ca_locations() -> list[dict[str, str]]:
    """CA bundle files and directories named by the installers' settings."""
    configured = [os.environ.get(name, "") for name in _BUNDLE_VARIABLES]
    locations: list[dict[str, str]] = []
    for raw in (*configured, *_pip_config_certs()):
        path = raw.strip()
        if not path:
            continue
        location = {_location_key(path): path}
        if location not in locations:
            locations.append(location)
    return locations


def _location_key(path: str) -> str:
    return "capath" if os.path.isdir(path) else "cafile"


def _pip_config_certs() -> list[str]:
    """CA bundles named by pip's ``cert`` setting in the files pip reads."""
    certs: list[str] = []
    for file in _pip_config_files():
        parser = configparser.ConfigParser(interpolation=None)
        try:
            if not parser.read(file, encoding="utf-8"):
                continue
        except (OSError, UnicodeDecodeError, configparser.Error):
            continue
        for section in _PIP_CERT_SECTIONS:
            value = parser.get(section, "cert", fallback="").strip()
            if value:
                certs.append(os.path.expandvars(value))
    return certs


def _pip_config_files() -> list[Path]:
    """Every location pip documents for its configuration, plus PIP_CONFIG_FILE.

    All of them are read rather than resolving pip's precedence between
    them: trusting a CA bundle that pip was given at any level is the goal,
    and a missing file costs nothing.
    """
    override = os.environ.get("PIP_CONFIG_FILE")
    if override == os.devnull:
        return []
    home = Path.home()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    windows = [
        Path(base) / "pip"
        for base in (os.environ.get("APPDATA"), os.environ.get("PROGRAMDATA"))
        if base
    ]
    directories = [
        Path(sys.prefix),
        home / ".pip",
        home / "pip",
        config_home / "pip",
        home / "Library" / "Application Support" / "pip",
        *_GLOBAL_PIP_CONFIG_DIRS,
        *windows,
    ]
    files = [Path(override)] if override else []
    for directory in directories:
        files.extend(directory / name for name in _PIP_CONFIG_NAMES)
    return files
