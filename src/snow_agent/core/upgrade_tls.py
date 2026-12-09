"""TLS trust for the ``snow upgrade`` version check.

The check has to reach PyPI wherever the installers can. pip (24.2 and
later), uv and pipx trust the operating system's certificate store, where
managed networks put the root certificate of their TLS-inspecting proxy.
``ssl.create_default_context()`` reads only OpenSSL's default paths and
rejects that chain with ``CERTIFICATE_VERIFY_FAILED``, so ``pip install
--upgrade snow-agent`` works on such a network while the check fails.

``trusted_context`` trusts the system store through ``truststore``, the
library pip uses, and adds every CA bundle the installers are configured
with, so the check needs no setting of its own:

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
import ssl
import sys
from pathlib import Path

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
        # Unsupported platform or Python build: OpenSSL's default paths.
        return ssl.create_default_context()
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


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
