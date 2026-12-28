"""Upgrade the running snow-agent install to the latest stable PyPI release.

The version check always uses the public PyPI JSON API. It follows curl's
proxy environment (``https_proxy``, otherwise ``all_proxy``, honoring
``no_proxy``) and the operating-system proxy when those variables are unset.
TLS verification stays enabled and trusts what the installers trust (see
``tls_trust``). The install step follows how this process was
installed: pip in the current interpreter, pipx, or ``uv tool``. Editable
checkouts, local or VCS installs, and one-shot uvx environments are not replaced.
A uv tool install pinned to an exact version (``uv tool install
snow-agent==X.Y.Z``) is reinstalled with ``snow-agent@latest``: ``uv tool
upgrade`` leaves a pinned tool untouched and still exits 0. Both uv commands
pass ``--reinstall-package snow-agent`` (implying a cache refresh for it) so
cached PyPI index metadata cannot hide a release published moments ago.
"""

from __future__ import annotations

import base64
import http.client
import importlib.metadata
import importlib.util
import io
import ipaddress
import json
import os
import re
import shutil
import site
import socket
import ssl
import subprocess
import sys
import sysconfig
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from . import tls_trust
from .errors import SnowError
from .logutil import log_event

PACKAGE = "snow-agent"
PYPI_JSON_URL = "https://pypi.org/pypi/snow-agent/json"
CHECK_TIMEOUT_S = 20.0
UPGRADE_TIMEOUT_S = 180.0
_MAX_BODY = 2 * 1024 * 1024
_PYPI_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
_STABLE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_SOCKS_SCHEMES = frozenset({"socks", "socks4", "socks4a", "socks5", "socks5h"})
_DEFAULT_PROXY_PORT = 1080
_ADDR_ATTEMPT_S = 2.0
_OUTPUT_TAIL = 800


@dataclass(frozen=True)
class InstallEnv:
    """Facts about the install that is executing this process."""

    distribution_found: bool
    direct_url: dict[str, Any] | None
    prefix: str
    in_venv: bool
    externally_managed: bool
    user_site_install: bool
    uv_receipt: bool
    uv_pinned: bool
    uv_cache: bool
    pipx_env: bool
    python: str
    pip_available: bool
    uv_bin: str
    pipx_bin: str


@dataclass(frozen=True)
class InstallInfo:
    """How, and whether, this process can be upgraded in place."""

    installer: str
    can_upgrade: bool
    command: tuple[str, ...]
    refusal_code: str
    refusal_template: str
    refusal_steps: tuple[str, ...]


def upgrade(*, check_only: bool = False, opener=None) -> dict[str, Any]:
    """Compare this process with PyPI and maybe upgrade it.

    ``opener`` replaces ``urllib.request.urlopen`` in tests. The installer
    subprocess is ``run_command`` so tests can replace that global.
    """
    current = __version__
    current_key = _version_key(current)
    info = inspect_install()
    try:
        payload = fetch_pypi_payload(opener=opener)
        latest = select_latest_version(payload)
    except SnowError as err:
        raise _check_failed(err, info) from err
    latest_key = _version_key(latest)
    newer = latest_key > current_key
    blocker = info.refusal_code if newer and not info.can_upgrade else None
    result: dict[str, Any] = {
        "version": current,
        "latest_version": latest,
        "installed_version": current,
        "update_available": newer,
        "updated": False,
        "installer": info.installer,
        "can_upgrade": info.can_upgrade,
        "blocker": blocker,
        "checked_only": check_only,
        "restart_required": False,
        "next_steps": _pending_steps(info, newer=newer, check_only=check_only),
    }
    if not newer or check_only:
        log_event(
            "upgrade",
            installer=info.installer,
            updated=False,
            checked_only=check_only,
            latest=latest,
        )
        return result
    if not info.can_upgrade:
        _log_failure(info, info.refusal_code)
        raise SnowError(
            info.refusal_code,
            info.refusal_template.format(version=current, latest=latest),
            next_steps=info.refusal_steps,
            details={
                "version": current,
                "latest_version": latest,
                "installer": info.installer,
            },
        )
    if not info.command:
        _log_failure(info, "upgrade_tool_missing")
        raise SnowError(
            "upgrade_tool_missing",
            f"No upgrade command is available for the {info.installer} install.",
            next_steps=("Reinstall snow-agent with pip, pipx, or uv tool.",),
            details={"installer": info.installer},
        )
    installed = _run_upgrade(info, current=current, latest=latest)
    installed_key = _version_key(installed)
    result["installed_version"] = installed
    result["updated"] = installed_key > current_key
    result["update_available"] = latest_key > installed_key
    result["restart_required"] = result["updated"]
    result["blocker"] = None
    result["next_steps"] = ["snow-agent --version"] if result["updated"] else []
    log_event(
        "upgrade",
        installer=info.installer,
        updated=result["updated"],
        checked_only=False,
        latest=latest,
    )
    return result


def _check_failed(err: SnowError, info: InstallInfo) -> SnowError:
    """Name the installer's own command when the PyPI check is what failed.

    The check and the installer resolve trust and reach their index
    separately. Where only the installer gets through, its command is how
    this install is upgraded.
    """
    if err.code != "upgrade_check_failed" or not info.can_upgrade or not info.command:
        return err
    own_command = "Or upgrade without the PyPI check: " + " ".join(info.command)
    return SnowError(
        err.code,
        err.message,
        next_steps=(*err.next_steps, own_command),
        details=err.details,
    )


def inspect_install() -> InstallInfo:
    """Classify the install that is executing this process."""
    return classify_install(_live_env())


def classify_install(env: InstallEnv) -> InstallInfo:
    """Decide the upgrade command from install facts, without reading the OS."""
    if not env.distribution_found:
        return _refuse(
            "missing",
            "upgrade_not_installed",
            "snow-agent {version} is not installed as a package, so there is"
            " nothing to upgrade. PyPI latest is {latest}.",
            (
                "Install snow-agent with pip, pipx, or 'uv tool install snow-agent'.",
                "Then run 'snow-agent upgrade'.",
            ),
        )
    if _editable(env.direct_url):
        return _refuse(
            "editable",
            "upgrade_editable",
            "snow-agent {version} is an editable source checkout; PyPI {latest}"
            " was not installed over it.",
            (
                "Update this checkout from its source repository and reinstall"
                " the editable package.",
                "snow upgrade only replaces a non-editable pip, pipx, or uv tool install.",
            ),
        )
    if _unmanaged(env.direct_url):
        return _refuse(
            "unmanaged",
            "upgrade_unmanaged",
            "snow-agent {version} came from a local path or VCS URL, not a"
            " package index; PyPI {latest} was not installed over it.",
            (
                "Reinstall from the same local path or VCS URL to update this checkout.",
                "To use snow upgrade, reinstall snow-agent from PyPI with pip, pipx, or uv tool.",
            ),
        )
    parts = _path_parts(env.prefix)
    if env.uv_receipt or _has_uv_tool(parts):
        if env.uv_bin:
            # uv caches PyPI index metadata, so a release published minutes ago
            # can resolve as "Nothing to upgrade". --reinstall-package implies a
            # cache refresh for snow-agent only; the upgrade command runs after
            # PyPI already confirmed a newer version, so the forced reinstall
            # never fires without a real upgrade pending.
            if env.uv_pinned:
                # An exact pin (uv-receipt.toml has specifier "==X.Y.Z") makes
                # uv tool upgrade exit 0 without installing anything, so the
                # reinstall uv itself recommends replaces the pin instead.
                return _ready(
                    "uv",
                    (
                        env.uv_bin,
                        "tool",
                        "install",
                        "--reinstall-package",
                        PACKAGE,
                        f"{PACKAGE}@latest",
                    ),
                )
            return _ready(
                "uv",
                (env.uv_bin, "tool", "upgrade", "--reinstall-package", PACKAGE, PACKAGE),
            )
        return _refuse(
            "uv",
            "upgrade_tool_missing",
            "snow-agent {version} is a uv tool install, but 'uv' was not found"
            " on PATH. PyPI latest is {latest}.",
            ("Install uv, or run 'snow upgrade' from a shell where uv is on PATH.",),
        )
    if env.uv_cache or _has_uv_cache(parts):
        return _refuse(
            "ephemeral",
            "upgrade_ephemeral",
            "This process is a one-shot uvx or uv tool run of snow-agent"
            " {version}; it has no persistent install to replace. PyPI latest"
            " is {latest}.",
            (
                "Run 'uvx --refresh snow-agent' to start the latest release.",
                "Or install it persistently with 'uv tool install snow-agent',"
                " then run 'snow upgrade'.",
            ),
        )
    if env.pipx_env or _has_pipx(parts):
        if env.pipx_bin:
            return _ready("pipx", (env.pipx_bin, "upgrade", PACKAGE))
        return _refuse(
            "pipx",
            "upgrade_tool_missing",
            "snow-agent {version} is a pipx install, but 'pipx' was not found"
            " on PATH. PyPI latest is {latest}.",
            ("Install pipx, or run 'snow upgrade' from a shell where pipx is on PATH.",),
        )
    if not env.python or not env.pip_available:
        return _refuse(
            "pip",
            "upgrade_tool_missing",
            "snow-agent {version} is a pip install, but pip is not available"
            " in this interpreter. PyPI latest is {latest}.",
            ("Install pip for this Python, or reinstall snow-agent with pipx or uv tool.",),
        )
    return _ready("pip", _pip_command(env))


def _failure_reason(err: BaseException) -> str:
    """Underlying error text for ``details.reason``, without URL userinfo."""
    if isinstance(err, urllib.error.HTTPError):
        text = f"HTTP {err.code}: {err.reason}"
    else:
        reason = getattr(err, "reason", None)
        if isinstance(reason, BaseException):
            text = f"{type(reason).__name__}: {_ssl_error_text(reason)}"
        elif isinstance(reason, str) and reason.strip():
            text = reason.strip()
        else:
            text = str(err).strip() or type(err).__name__
    return scrub_text(text).strip() or type(err).__name__


def _ssl_error_text(err: BaseException) -> str:
    """``str()`` of an ``ssl.SSLError``, without the tuple around its message.

    A rejection raised by the operating system's trust evaluation carries
    the system's message as the only argument, which ``SSLError.__str__``
    renders as a tuple.
    """
    if isinstance(err, ssl.SSLError) and len(err.args) == 1 and isinstance(err.args[0], str):
        return err.args[0]
    return str(err)


def _proxy_map() -> dict[str, str]:
    """Scheme to proxy URL, from the environment or the operating-system proxy."""
    found = urllib.request.getproxies()
    return {key: value for key, value in found.items() if isinstance(value, str)}


def _ascii_host(host: str) -> str:
    if ":" in host:
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _normalize_proxy(raw: str, key: str) -> str:
    """Turn a curl-style proxy value into an absolute proxy URL.

    A value without a scheme is an HTTP proxy, matching curl. The macOS system
    SOCKS entry is reported as ``http://host:port`` under the ``socks`` key;
    that key is still a SOCKS proxy. The default port is curl's 1080.
    """
    text = raw.strip()
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "http").lower()
    if key == "socks" and scheme not in _SOCKS_SCHEMES:
        scheme = "socks5"
    host = parsed.hostname
    if not host:
        raise OSError("proxy URL has no host")
    port = parsed.port or _DEFAULT_PROXY_PORT
    auth = ""
    if parsed.username is not None:
        user = urllib.parse.quote(urllib.parse.unquote(parsed.username), safe="")
        if parsed.password is None:
            auth = f"{user}@"
        else:
            password = urllib.parse.quote(urllib.parse.unquote(parsed.password), safe="")
            auth = f"{user}:{password}@"
    host_text = f"[{host}]" if ":" in host else host
    return f"{scheme}://{auth}{host_text}:{port}"


def _select_proxy(hostname: str) -> str | None:
    """Proxy URL curl would use for an HTTPS request to ``hostname``.

    ``https_proxy`` wins over ``all_proxy``. ``http_proxy`` is not used for
    HTTPS. When no proxy environment variable is set, ``getproxies`` supplies
    the macOS or Windows system proxy, including a SOCKS-only system proxy.
    ``no_proxy`` and the system bypass list skip the proxy.
    """
    if hostname and urllib.request.proxy_bypass(hostname):
        return None
    proxies = _proxy_map()
    for key in ("https", "all", "socks"):
        raw = proxies.get(key, "").strip()
        if raw:
            return _normalize_proxy(raw, key)
    return None


def _client_context() -> ssl.SSLContext:
    """Default TLS context: the installers' trust. Verification stays enabled."""
    context = tls_trust.trusted_context()
    context.set_alpn_protocols(["http/1.1"])
    if getattr(context, "post_handshake_auth", None) is not None:
        context.post_handshake_auth = True
    return context


def _timeout_seconds(timeout: object) -> float:
    if isinstance(timeout, (int, float)) and timeout > 0:
        return float(timeout)
    return CHECK_TIMEOUT_S


def _tcp_connect(host: str, port: int, timeout: float) -> socket.socket:
    """Connect, trying each resolved address before the overall deadline.

    A refused or black-holed address does not consume the whole timeout when
    another address is available, which is the case curl covers with Happy
    Eyeballs.
    """
    deadline = time.monotonic() + timeout
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise
    addresses: list[tuple[int, int, int, tuple]] = []
    seen: set[tuple] = set()
    for family, socktype, proto, _canon, sockaddr in infos:
        key = (family, sockaddr)
        if key in seen:
            continue
        seen.add(key)
        addresses.append((family, socktype, proto, sockaddr))
    if not addresses:
        raise OSError(f"could not resolve {host}")
    last: Exception | None = None
    for index, (family, socktype, proto, sockaddr) in enumerate(addresses):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempt = remaining if index == len(addresses) - 1 else min(_ADDR_ATTEMPT_S, remaining)
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(attempt)
            sock.connect(sockaddr)
            sock.settimeout(timeout)
            return sock
        except OSError as err:
            last = err
            sock.close()
    if last is None:
        raise TimeoutError(f"timed out connecting to {host}")
    raise last


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("proxy closed the connection")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_http_header(sock) -> bytes:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("proxy closed during CONNECT")
        data += chunk
        if len(data) > 65536:
            raise OSError("proxy CONNECT response too large")
    return bytes(data)


def _proxy_auth_header(parsed: urllib.parse.SplitResult) -> str:
    if parsed.username is None:
        return ""
    user = urllib.parse.unquote(parsed.username)
    password = urllib.parse.unquote(parsed.password or "")
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Proxy-Authorization: Basic {token}\r\n"


def _send_connect(sock, host: str, port: int, parsed: urllib.parse.SplitResult) -> None:
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    payload = (
        f"CONNECT {authority} HTTP/1.1\r\n"
        f"Host: {authority}\r\n"
        f"{_proxy_auth_header(parsed)}"
        "\r\n"
    ).encode("ascii")
    sock.sendall(payload)
    header = _read_http_header(sock)
    status = header.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace").strip()
    parts = status.split()
    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    if code != 200:
        raise OSError(f"Tunnel connection failed: {status}")


class _TunnelIO(io.RawIOBase):
    """Binary reader over a TLS stream that is itself tunneled through TLS."""

    def __init__(self, tunnel: _NestedTLS) -> None:
        self._tunnel = tunnel

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        data = self._tunnel.recv(len(buffer))
        size = len(data)
        buffer[:size] = data
        return size


class _NestedTLS:
    """TLS to the origin, carried inside an already-encrypted proxy socket.

    ``SSLContext.wrap_socket`` cannot nest TLS: it would handshake on the raw
    file descriptor and skip the proxy's TLS. This speaks the inner handshake
    through the outer socket.
    """

    def __init__(self, outer, context: ssl.SSLContext, server_hostname: str) -> None:
        self._outer = outer
        self._incoming = ssl.MemoryBIO()
        self._outgoing = ssl.MemoryBIO()
        self._ssl = context.wrap_bio(
            self._incoming,
            self._outgoing,
            server_hostname=server_hostname,
        )
        self._handshake()

    def _flush(self) -> None:
        data = self._outgoing.read()
        if data:
            self._outer.sendall(data)

    def _read_more(self) -> None:
        self._flush()
        chunk = self._outer.recv(16384)
        if not chunk:
            self._incoming.write_eof()
            raise ConnectionError("connection closed during TLS handshake")
        self._incoming.write(chunk)

    def _handshake(self) -> None:
        while True:
            try:
                self._ssl.do_handshake()
                self._flush()
                return
            except ssl.SSLWantReadError:
                self._read_more()
            except ssl.SSLWantWriteError:
                self._flush()

    def recv(self, size: int) -> bytes:
        while True:
            try:
                data = self._ssl.read(size)
                self._flush()
                return data
            except ssl.SSLWantReadError:
                self._read_more()
            except ssl.SSLWantWriteError:
                self._flush()

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            try:
                sent = self._ssl.write(view)
                self._flush()
                view = view[sent:]
            except ssl.SSLWantReadError:
                self._read_more()
            except ssl.SSLWantWriteError:
                self._flush()

    def settimeout(self, timeout) -> None:
        self._outer.settimeout(timeout)

    def makefile(self, mode: str = "rb", buffering=None, *args, **kwargs):
        if "b" not in mode or "r" not in mode:
            raise OSError(f"unsupported socket mode {mode}")
        return io.BufferedReader(_TunnelIO(self))

    def close(self) -> None:
        try:
            self._ssl.unwrap()
        except ssl.SSLError:
            pass
        self._flush()
        self._outer.close()


def _socks_connect(parsed: urllib.parse.SplitResult, host: str, port: int, timeout: float):
    scheme = parsed.scheme.lower()
    if scheme == "socks":
        scheme = "socks5"
    proxy_host = parsed.hostname or ""
    proxy_port = parsed.port or _DEFAULT_PROXY_PORT
    sock = _tcp_connect(proxy_host, proxy_port, timeout)
    try:
        sock.settimeout(timeout)
        if scheme in {"socks5", "socks5h"}:
            _socks5_greet(sock, parsed)
            _socks5_connect(sock, scheme, host, port)
        else:
            _socks4_connect(sock, scheme, parsed, host, port)
        return sock
    except Exception:
        sock.close()
        raise


def _socks5_greet(sock, parsed: urllib.parse.SplitResult) -> None:
    user = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
    password = urllib.parse.unquote(parsed.password or "")
    if user is None:
        sock.sendall(b"\x05\x01\x00")
    else:
        sock.sendall(b"\x05\x02\x00\x02")
    version, method = _recv_exact(sock, 2)
    if version != 5:
        raise OSError(f"SOCKS5 proxy returned version {version}")
    if method == 2:
        if user is None:
            raise OSError("SOCKS5 proxy requires a username")
        raw_user = user.encode()
        raw_password = password.encode()
        if not raw_user or len(raw_user) > 255 or len(raw_password) > 255:
            raise OSError("SOCKS5 username or password has an unsupported length")
        sock.sendall(
            bytes([1, len(raw_user)]) + raw_user + bytes([len(raw_password)]) + raw_password
        )
        auth_version, status = _recv_exact(sock, 2)
        if auth_version != 1 or status != 0:
            raise OSError("SOCKS5 proxy rejected the username or password")
    elif method != 0:
        raise OSError(f"SOCKS5 proxy rejected authentication method {method}")


def _socks5_connect(sock, scheme: str, host: str, port: int) -> None:
    if scheme == "socks5h":
        domain = _ascii_host(host).encode("ascii")
        if len(domain) > 255:
            raise OSError("SOCKS5 target host name is too long")
        body = b"\x05\x01\x00\x03" + bytes([len(domain)]) + domain
    else:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        sockaddr = infos[0][4]
        ip = _ip_address(sockaddr[0])
        if ip.version == 4:
            body = b"\x05\x01\x00\x01" + ip.packed
        else:
            body = b"\x05\x01\x00\x04" + ip.packed
    sock.sendall(body + port.to_bytes(2, "big"))
    version, status, _reserved, atyp = _recv_exact(sock, 4)
    if version != 5:
        raise OSError(f"SOCKS5 proxy returned version {version}")
    if atyp == 1:
        _recv_exact(sock, 4)
    elif atyp == 3:
        _recv_exact(sock, _recv_exact(sock, 1)[0])
    elif atyp == 4:
        _recv_exact(sock, 16)
    _recv_exact(sock, 2)
    if status != 0:
        raise OSError(f"SOCKS5 proxy rejected the connection (status {status})")


def _ip_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return ipaddress.ip_address(text)


def _socks4_connect(sock, scheme: str, parsed, host: str, port: int) -> None:
    user = urllib.parse.unquote(parsed.username or "").encode("ascii", "replace")
    if scheme == "socks4a":
        domain = _ascii_host(host).encode("ascii")
        request = (
            b"\x04\x01"
            + port.to_bytes(2, "big")
            + b"\x00\x00\x00\x01"
            + user
            + b"\x00"
            + domain
            + b"\x00"
        )
    else:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        ip = _ip_address(infos[0][4][0]).packed
        request = b"\x04\x01" + port.to_bytes(2, "big") + ip + user + b"\x00"
    sock.sendall(request)
    reply = _recv_exact(sock, 8)
    if reply[1] != 0x5A:
        raise OSError(f"SOCKS4 proxy rejected the connection (status {reply[1]})")


def _open_proxy_tunnel(
    proxy_url: str,
    host: str,
    port: int,
    timeout: float,
    context: ssl.SSLContext,
):
    """Return a socket that already speaks TLS to ``host`` through the proxy."""
    parsed = urllib.parse.urlsplit(proxy_url)
    scheme = parsed.scheme.lower()
    target = _ascii_host(host)
    if scheme in _SOCKS_SCHEMES or scheme == "socks":
        tunnel = _socks_connect(parsed, target, port, timeout)
        try:
            tunnel.settimeout(timeout)
            return context.wrap_socket(tunnel, server_hostname=target)
        except Exception:
            tunnel.close()
            raise
    proxy_host = parsed.hostname or ""
    proxy_port = parsed.port or _DEFAULT_PROXY_PORT
    sock = _tcp_connect(proxy_host, proxy_port, timeout)
    try:
        sock.settimeout(timeout)
        if scheme == "https":
            sock = context.wrap_socket(sock, server_hostname=_ascii_host(proxy_host))
        _send_connect(sock, target, port, parsed)
        if scheme == "https":
            return _NestedTLS(sock, context, target)
        return context.wrap_socket(sock, server_hostname=target)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class _SnowHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that can reach the origin directly or through a proxy."""

    def __init__(
        self,
        host,
        port=None,
        *,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        context=None,
        proxy=None,
    ):
        super().__init__(host, port, timeout=timeout, context=context)
        self._snow_proxy = proxy

    def connect(self) -> None:
        timeout = _timeout_seconds(self.timeout)
        server_name = _ascii_host(self.host)
        if self._snow_proxy:
            self.sock = _open_proxy_tunnel(
                self._snow_proxy,
                server_name,
                self.port,
                timeout,
                self._context,
            )
            return
        raw = _tcp_connect(server_name, self.port, timeout)
        raw.settimeout(timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=server_name)


class _SnowHTTPSHandler(urllib.request.HTTPSHandler):
    """Open HTTPS URLs with curl-compatible proxy selection."""

    def https_open(self, req):
        hostname = urllib.parse.urlparse(req.full_url).hostname or ""
        proxy = _select_proxy(hostname)

        def factory(host, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, context=None, **kwargs):
            return _SnowHTTPSConnection(
                host,
                timeout=timeout,
                context=context or self._context,
                proxy=proxy,
            )

        return self.do_open(factory, req, context=self._context)


def _build_opener(context: ssl.SSLContext | None = None) -> urllib.request.OpenerDirector:
    # An explicit empty ProxyHandler stops urllib from applying getproxies()
    # itself. urllib drops all_proxy for https:// URLs and speaks HTTP CONNECT
    # at a SOCKS proxy.
    handler = _SnowHTTPSHandler(context=context or _client_context())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), handler)


def _open_request(request, timeout, *, context: ssl.SSLContext | None = None):
    return _build_opener(context).open(request, timeout=timeout)


def fetch_pypi_payload(opener=None) -> dict[str, Any]:
    """Read the snow-agent project JSON from public PyPI."""
    open_fn = opener or _open_request
    request = urllib.request.Request(
        PYPI_JSON_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": f"snow-agent/{__version__}",
        },
    )
    try:
        with open_fn(request, timeout=CHECK_TIMEOUT_S) as response:
            final = response.geturl()
            _require_pypi_url(final)
            body = response.read(_MAX_BODY + 1)
    except SnowError:
        raise
    except Exception as err:
        raise SnowError(
            "upgrade_check_failed",
            "Could not read the latest snow-agent release from PyPI.",
            next_steps=(
                "Check network access to https://pypi.org and retry 'snow-agent upgrade'.",
            ),
            details={"reason": _failure_reason(err)},
        ) from err
    if len(body) > _MAX_BODY:
        raise SnowError(
            "upgrade_check_failed",
            "The PyPI version response was larger than expected.",
            next_steps=("Retry 'snow-agent upgrade'.",),
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not return JSON for the snow-agent project.",
            next_steps=(_WINDOWS_RETRY if getattr(err, "winerror", None) in (5, 32)
                        else ("Retry 'snow-agent upgrade'.",)),
            details={"reason": _failure_reason(err)},
        ) from err
    if not isinstance(payload, dict):
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not return a JSON object for the snow-agent project.",
            next_steps=("Retry 'snow-agent upgrade'.",),
        )
    return payload


def select_latest_version(payload: dict[str, Any]) -> str:
    """Highest installable X.Y.Z release, skipping pre-releases and yanked files."""
    releases = payload.get("releases")
    if not isinstance(releases, dict):
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not list releases of snow-agent.",
            next_steps=("Retry 'snow-agent upgrade' later.",),
        )
    best: tuple[int, int, int] | None = None
    best_name = ""
    for name, files in releases.items():
        if not isinstance(name, str):
            continue
        match = _STABLE_RE.fullmatch(name)
        if match is None or not _installable(files):
            continue
        key = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or key > best:
            best = key
            best_name = name
    if not best_name:
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not list an installable stable release of snow-agent.",
            next_steps=("Retry 'snow-agent upgrade' later.",),
        )
    return best_name


def run_command(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an upgrade or version-probe command without a shell."""
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=UPGRADE_TIMEOUT_S,
        check=False,
    )


def scrub_text(text: str) -> str:
    """Drop userinfo from URLs so index credentials cannot reach the output."""
    return _URL_USERINFO_RE.sub(r"\1", text or "")


_WINDOWS_RETRY = (
    "Close running Snow processes and retry with 'python -m snow_agent upgrade' "
    "or 'python -m pip install --upgrade snow-agent' in the installation environment.",
)


def _run_upgrade(info: InstallInfo, *, current: str, latest: str) -> str:
    completed = _invoke(list(info.command))
    output = _combined_output(completed)
    if completed.returncode != 0:
        if os.name == "nt" and re.search(r"WinError (?:5|32)\b", output, re.I):
            raise SnowError("upgrade_failed", "Windows could not replace the running launcher.",
                            next_steps=_WINDOWS_RETRY)
        if _pip_module_missing(info, output):
            _log_failure(info, "upgrade_tool_missing")
            raise SnowError(
                "upgrade_tool_missing",
                f"snow-agent {current} is a pip install, but this interpreter"
                f" cannot run pip. PyPI latest is {latest}.",
                next_steps=(
                    "Install pip for this Python, or reinstall snow-agent with pipx or uv tool.",
                ),
                details=_failure_details(info, current, latest, completed.returncode, output),
            )
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command exited {completed.returncode}.",
            next_steps=("Retry 'snow-agent upgrade' after the package index is reachable.",),
            details=_failure_details(info, current, latest, completed.returncode, output),
        )
    probed = _invoke(_version_probe_argv())
    probe_output = _combined_output(probed)
    installed = _parse_probe(probed.stdout) if probed.returncode == 0 else None
    if installed is None:
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command finished, but the installed"
            " version could not be read.",
            next_steps=("Run 'snow-agent --version' in a new shell.",),
            details=_failure_details(info, current, latest, probed.returncode, probe_output),
        )
    if _version_key(installed) <= _version_key(current):
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command finished, but snow-agent is"
            f" still {installed} (latest on PyPI is {latest}).",
            next_steps=(
                "Check the active package index and any version constraints,"
                " then retry 'snow-agent upgrade'.",
                "Run 'snow-agent --version' in a new shell to see what is installed.",
            ),
            details=_failure_details(info, current, latest, completed.returncode, output),
        )
    return installed


def _invoke(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return run_command(argv)
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "upgrade_failed",
            "The upgrade command timed out.",
            next_steps=("Retry 'snow-agent upgrade' when the package index is reachable.",),
        ) from err
    except FileNotFoundError as err:
        raise SnowError(
            "upgrade_tool_missing",
            "The upgrade command could not be started.",
            next_steps=("Install the tool that manages this snow-agent install and retry.",),
        ) from err
    except OSError as err:
        raise SnowError(
            "upgrade_failed",
            f"The upgrade command could not be started ({type(err).__name__}).",
            next_steps=(_WINDOWS_RETRY if getattr(err, "winerror", None) in (5, 32)
                        else ("Retry 'snow-agent upgrade'.",)),
            details={"reason": _failure_reason(err)},
        ) from err


def _version_probe_argv() -> list[str]:
    python = sys.executable or "python3"
    return [
        python,
        "-c",
        "import importlib.metadata as m; print(m.version('snow-agent'))",
    ]


def _parse_probe(stdout: str) -> str | None:
    for line in reversed((stdout or "").splitlines()):
        candidate = line.strip()
        if _STABLE_RE.fullmatch(candidate):
            return candidate
    return None


def _pending_steps(info: InstallInfo, *, newer: bool, check_only: bool) -> list[str]:
    if not newer:
        return []
    if info.can_upgrade and check_only:
        return ["snow-agent upgrade"]
    if not info.can_upgrade:
        return list(info.refusal_steps)
    return []


def _failure_details(
    info: InstallInfo,
    current: str,
    latest: str,
    exit_code: int,
    output: str,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "version": current,
        "latest_version": latest,
        "installer": info.installer,
        "exit_code": exit_code,
    }
    tail = _tail(output)
    if tail:
        details["output"] = tail
    return details


def _combined_output(proc: subprocess.CompletedProcess[str]) -> str:
    return scrub_text(f"{proc.stdout or ''}\n{proc.stderr or ''}")


def _tail(text: str) -> str:
    cleaned = scrub_text(text).strip()
    if len(cleaned) <= _OUTPUT_TAIL:
        return cleaned
    return cleaned[-_OUTPUT_TAIL:]


def _pip_module_missing(info: InstallInfo, output: str) -> bool:
    return info.installer == "pip" and "No module named pip" in output


def _log_failure(info: InstallInfo, code: str) -> None:
    log_event("upgrade", installer=info.installer, result="failed", code=code)


def _version_key(text: str) -> tuple[int, int, int]:
    match = _STABLE_RE.fullmatch(text.strip())
    if match is None:
        raise SnowError(
            "upgrade_version_unsupported",
            f"Version {text!r} is not an X.Y.Z release, so it cannot be compared with PyPI.",
            next_steps=("Install a stable snow-agent release, then run 'snow-agent upgrade'.",),
        )
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _installable(files: object) -> bool:
    if not isinstance(files, list) or not files:
        return False
    for item in files:
        if isinstance(item, dict) and not item.get("yanked"):
            return True
    return False


def _editable(direct: dict[str, Any] | None) -> bool:
    if not direct:
        return False
    dir_info = direct.get("dir_info")
    return isinstance(dir_info, dict) and dir_info.get("editable") is True


def _unmanaged(direct: dict[str, Any] | None) -> bool:
    if not direct:
        return False
    if direct.get("vcs_info") or isinstance(direct.get("dir_info"), dict):
        return True
    url = str(direct.get("url") or "")
    return urllib.parse.urlparse(url).scheme == "file"


def _ready(installer: str, command: tuple[str, ...]) -> InstallInfo:
    return InstallInfo(
        installer=installer,
        can_upgrade=True,
        command=command,
        refusal_code="",
        refusal_template="",
        refusal_steps=(),
    )


def _refuse(
    installer: str,
    code: str,
    template: str,
    steps: tuple[str, ...],
) -> InstallInfo:
    return InstallInfo(
        installer=installer,
        can_upgrade=False,
        command=(),
        refusal_code=code,
        refusal_template=template,
        refusal_steps=steps,
    )


def _pip_command(env: InstallEnv) -> tuple[str, ...]:
    command = [
        env.python,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--disable-pip-version-check",
    ]
    if env.user_site_install and not env.in_venv:
        command.append("--user")
    if env.externally_managed and not env.in_venv:
        command.append("--break-system-packages")
    command.append(PACKAGE)
    return tuple(command)


def _path_parts(prefix: str) -> list[str]:
    return [part.lower() for part in prefix.replace("\\", "/").split("/") if part]


def _uv_pinned(receipt: Path) -> bool:
    """Whether the uv tool receipt pins snow-agent with an ``==`` specifier.

    The receipt is written by uv as ``requirements = [{ name = "snow-agent",
    specifier = "==X.Y.Z" }]``. A receipt that cannot be read or parsed, or an
    interpreter without ``tomllib``, leaves the pin unknown and keeps
    ``uv tool upgrade``.
    """
    try:
        import tomllib

        with receipt.open("rb") as handle:
            document = tomllib.load(handle)
    except (ImportError, OSError, ValueError):
        return False
    tool = document.get("tool")
    requirements = tool.get("requirements") if isinstance(tool, dict) else None
    if not isinstance(requirements, list):
        return False
    for requirement in requirements:
        if not isinstance(requirement, dict) or requirement.get("name") != PACKAGE:
            continue
        specifier = requirement.get("specifier")
        if isinstance(specifier, str) and any(
            clause.strip().startswith("==") for clause in specifier.split(",")
        ):
            return True
    return False


def _has_uv_tool(parts: list[str]) -> bool:
    for index in range(len(parts) - 1):
        if parts[index] == "uv" and parts[index + 1] == "tools":
            return True
    return False


def _has_uv_cache(parts: list[str]) -> bool:
    for index, part in enumerate(parts):
        if part != "uv":
            continue
        rest = parts[index + 1 :]
        if not rest:
            continue
        if rest[0].startswith("environments") or rest[0].startswith("archive"):
            return True
        if rest[0] == "cache" and any(
            item.startswith("environments") or item.startswith("archive") for item in rest[1:]
        ):
            return True
    return False


def _has_pipx(parts: list[str]) -> bool:
    for index in range(len(parts) - 1):
        if parts[index] == "pipx" and parts[index + 1] in {"venvs", "shared"}:
            return True
    return False


def _require_pypi_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _PYPI_HOSTS:
        raise SnowError(
            "upgrade_check_failed",
            "The PyPI version check was redirected away from pypi.org.",
            next_steps=(
                "Retry 'snow-agent upgrade' on a network that reaches https://pypi.org.",
            ),
        )


def _live_env() -> InstallEnv:
    dist = _distribution()
    prefix = Path(sys.prefix)
    receipt = prefix / "uv-receipt.toml"
    return InstallEnv(
        distribution_found=dist is not None,
        direct_url=_direct_url(dist),
        prefix=str(prefix),
        in_venv=sys.prefix != sys.base_prefix,
        externally_managed=_externally_managed(),
        user_site_install=_user_site_install(dist),
        uv_receipt=receipt.is_file(),
        uv_pinned=_uv_pinned(receipt),
        uv_cache=_under(prefix, os.environ.get("UV_CACHE_DIR")),
        pipx_env=_under(prefix, os.environ.get("PIPX_HOME")),
        python=sys.executable or "",
        pip_available=importlib.util.find_spec("pip") is not None,
        uv_bin=shutil.which("uv") or "",
        pipx_bin=shutil.which("pipx") or "",
    )


def _distribution():
    try:
        return importlib.metadata.distribution(PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return None


def _direct_url(dist) -> dict[str, Any] | None:
    if dist is None:
        return None
    raw = dist.read_text("direct_url.json")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"url": "file://invalid-direct-url"}
    if not isinstance(parsed, dict):
        return {"url": "file://invalid-direct-url"}
    return parsed


def _user_site_install(dist) -> bool:
    if dist is None or sys.prefix != sys.base_prefix:
        return False
    try:
        user_site = site.getusersitepackages()
    except Exception:
        return False
    if not isinstance(user_site, str) or not user_site:
        return False
    try:
        user_root = Path(user_site).resolve()
        location = Path(str(dist.locate_file(""))).resolve()
    except OSError:
        return False
    return location == user_root or user_root in location.parents


def _externally_managed() -> bool:
    if sys.prefix != sys.base_prefix:
        return False
    stdlib = Path(sysconfig.get_path("stdlib"))
    return (stdlib / "EXTERNALLY-MANAGED").is_file()


def _under(prefix: Path, root: str | None) -> bool:
    if not root:
        return False
    try:
        prefix.resolve().relative_to(Path(root).expanduser().resolve())
    except (OSError, ValueError):
        return False
    return True
