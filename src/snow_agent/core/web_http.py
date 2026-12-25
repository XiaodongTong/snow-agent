"""Interruptible HTTP transport shared by WebFetch and the search providers.

Every tool call owns an :class:`AbortScope`. The scope registers each network
socket the call opens and ``abort`` shuts them all down, so a request blocked
on a response header or a body chunk returns at once when the user stops the
turn instead of waiting out its timeout. Stopping is a flag: the transport
error an aborted read raises differs by phase (a reset connection, a
truncated body), so cancellation is always recognised from the scope, never
from the exception type. A socket that is still being connected cannot be
reached yet; it is shut down the moment it registers, and every later step
fails fast, which bounds the one remaining window by the connect timeout.

Deadlines are per request: ``WEB_CONNECT_TIMEOUT`` for the connection,
``WEB_READ_TIMEOUT`` for any single read, and a caller-given total budget.
The body is streamed and capped at ``max_bytes`` (decompressed); reaching the
cap stops the reading and marks the response truncated rather than failing.

``httpx2`` and its ``httpcore2`` backend load lazily: reading CLI help never
imports the HTTP stack.
"""

from __future__ import annotations

import contextlib
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

from .. import __version__

#: Seconds allowed for the TCP/TLS connection of each request.
WEB_CONNECT_TIMEOUT = 10.0
#: Seconds any single read of one request may wait for the next bytes.
WEB_READ_TIMEOUT = 30.0

_USER_AGENT = f"snow-agent/{__version__}"
_CHARSET_RE = re.compile(r"charset\s*=\s*\"?([A-Za-z0-9_.:-]+)", re.IGNORECASE)


class WebAborted(Exception):
    """The user stopped the turn; the call was cut off and completed nothing."""


class WebHttpError(Exception):
    """A transport failure labelled with a stable category."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        #: ``timeout``, ``unreachable`` or ``invalid_url``.
        self.category = category
        self.message = message


class AbortScope:
    """The open network streams of one tool call, shut down together on stop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: set[_RegisteredStream] = set()
        self._aborted = threading.Event()

    @property
    def aborted(self) -> bool:
        """Whether :meth:`abort` was called."""
        return self._aborted.is_set()

    def check(self) -> None:
        """Raise :class:`WebAborted` once the call was stopped."""
        if self._aborted.is_set():
            raise WebAborted("The call was stopped.")

    def abort(self) -> None:
        """Stop the call: no later step runs and every open socket is closed."""
        self._aborted.set()
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            stream.shutdown()

    def _register(self, stream: _RegisteredStream) -> _RegisteredStream:
        with self._lock:
            aborted = self._aborted.is_set()
            if not aborted:
                self._streams.add(stream)
        if aborted:
            stream.shutdown()  # stopped while the connection was being set up
        return stream

    def _unregister(self, stream: _RegisteredStream) -> None:
        with self._lock:
            self._streams.discard(stream)


class _RegisteredStream:
    """A ``httpcore2`` network stream whose socket the scope can shut down."""

    def __init__(self, inner: Any, scope: AbortScope) -> None:
        self._inner = inner
        self._scope = scope

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, timeout)

    def close(self) -> None:
        self._scope._unregister(self)
        self._inner.close()

    def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        # TLS upgrades the stream in place; the registered wrapper stays the
        # one object the scope holds, so an abort still reaches the socket.
        self._inner = self._inner.start_tls(ssl_context, server_hostname, timeout)
        return self

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)

    def shutdown(self) -> None:
        sock = self._inner.get_extra_info("socket")
        if sock is None:
            return
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


class _AbortableBackend:
    """``httpcore2`` network backend that routes every new stream through the scope."""

    def __init__(self, scope: AbortScope) -> None:
        import httpcore2

        self._scope = scope
        self._base = httpcore2.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        self._scope.check()  # never open a connection for a stopped call
        stream = self._base.connect_tcp(host, port, timeout, local_address, socket_options)
        return self._scope._register(_RegisteredStream(stream, self._scope))

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> Any:
        self._scope.check()
        stream = self._base.connect_unix_socket(path, timeout, socket_options)
        return self._scope._register(_RegisteredStream(stream, self._scope))

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _client(scope: AbortScope) -> Any:
    """A one-call ``httpx2`` client whose connections the scope can abort."""
    import httpx2

    from .tls_trust import trusted_context

    transport = httpx2.HTTPTransport(verify=trusted_context())
    # httpx2 exposes no public option for a custom network backend, so this
    # is the one private name the module relies on; the abort tests fail if
    # an upgrade ever moves it.
    transport._pool._network_backend = _AbortableBackend(scope)
    return httpx2.Client(
        transport=transport,
        timeout=httpx2.Timeout(WEB_READ_TIMEOUT, connect=WEB_CONNECT_TIMEOUT),
        headers={"User-Agent": _USER_AGENT},
    )


def content_type_and_charset(content_type: str | None) -> tuple[str | None, str | None]:
    """Split a ``Content-Type`` header into its lower-cased media type and charset."""
    if not content_type:
        return None, None
    media, _, params = content_type.partition(";")
    match = _CHARSET_RE.search(params)
    return media.strip().lower() or None, match.group(1) if match else None


@dataclass(frozen=True)
class WebResponse:
    """One completed exchange: status, lower-cased headers and the capped body."""

    status: int
    headers: dict[str, str]
    body: bytes
    #: ``True`` when reading stopped at ``max_bytes`` and the body continues.
    truncated: bool
    content_type: str | None
    charset: str | None


def fetch(
    url: str,
    *,
    scope: AbortScope,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    max_bytes: int,
    total_timeout: float,
) -> WebResponse:
    """Send one request (no redirect following) and read its body up to ``max_bytes``.

    Raises :class:`WebAborted` when the call was stopped and
    :class:`WebHttpError` (``timeout`` / ``unreachable`` / ``invalid_url``)
    for transport failures; any HTTP status is returned, never raised.
    """
    import httpx2

    scope.check()
    deadline = time.monotonic() + total_timeout
    client = _client(scope)
    try:
        try:
            with client.stream(method, url, headers=headers, json=json_body) as response:
                scope.check()
                body = bytearray()
                truncated = False
                for chunk in response.iter_bytes():
                    scope.check()
                    if time.monotonic() > deadline:
                        raise WebHttpError(
                            "timeout",
                            f"The request to {url} exceeded the {total_timeout:g}s"
                            " total budget.",
                        )
                    room = max_bytes - len(body)
                    if len(chunk) >= room:
                        body += chunk[:room]
                        truncated = True
                        break
                    body += chunk
        except WebAborted:
            raise
        except WebHttpError:
            raise
        except httpx2.TimeoutException as err:
            raise _transport_error(
                scope, "timeout", f"The request to {url} timed out."
            ) from err
        except httpx2.ConnectError as err:
            raise _transport_error(
                scope, "unreachable", f"Could not connect to {url}."
            ) from err
        except (httpx2.InvalidURL, httpx2.UnsupportedProtocol) as err:
            raise _transport_error(scope, "invalid_url", f"Invalid URL {url!r}.") from err
        except httpx2.HTTPError as err:
            raise _transport_error(
                scope, "unreachable", f"The connection to {url} failed."
            ) from err
        except OSError as err:
            raise _transport_error(
                scope, "unreachable", f"Could not reach {url}."
            ) from err
        content_type = response.headers.get("content-type")
        media, charset = content_type_and_charset(content_type)
        return WebResponse(
            status=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=bytes(body),
            truncated=truncated,
            content_type=media,
            charset=charset,
        )
    finally:
        client.close()


def post_json(
    url: str,
    *,
    headers: dict[str, str],
    body: Any,
    scope: AbortScope,
    max_bytes: int,
) -> tuple[int, Any]:
    """POST a JSON body and return ``(status, decoded body)``.

    The decoded body is ``None`` when the response is not JSON (the status is
    still reported). Transport failures raise like :func:`fetch`.
    """
    import json

    request_headers = {"Accept": "application/json", **headers}
    response = fetch(
        url,
        scope=scope,
        method="POST",
        headers=request_headers,
        json_body=body,
        max_bytes=max_bytes,
        total_timeout=WEB_CONNECT_TIMEOUT + WEB_READ_TIMEOUT,
    )
    try:
        return response.status, json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        return response.status, None


def _transport_error(scope: AbortScope, category: str, message: str) -> Exception:
    """A stopped call reports the stop, whatever the dying connection raised."""
    if scope.aborted:
        return WebAborted("The call was stopped.")
    return WebHttpError(category, message)
