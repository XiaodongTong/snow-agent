"""A scriptable local HTTP server for the web tool tests.

Stands in for web pages and for search providers on a loopback port, so the
real ``httpx2`` transport runs end to end while nothing leaves the machine.
Routes are registered per path; each records its requests and can delay its
response head or drip its body, which drives the timeout and stop scenarios.
"""

from __future__ import annotations

import gzip
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Route:
    """One scripted response."""

    status: int = 200
    body: bytes = b""
    ctype: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    #: Seconds to wait before sending the response head.
    delay: float = 0.0
    #: Seconds to drip the body for, one byte at a time, after the head.
    drip: float = 0.0
    #: Whether to gzip-encode the body and say so.
    gzip: bool = False
    #: Set when a request for this route starts; lets a test wait for it.
    hit: threading.Event = field(default_factory=threading.Event)

    def reset(self) -> None:
        self.hit.clear()


@dataclass
class SeenRequest:
    """One request the server received."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body) if self.body else None


class LocalWeb:
    """The loopback server plus the registered routes and the requests seen."""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.requests: list[SeenRequest] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_one_request(self) -> None:
                # A client that stopped, timed out or hit a size cap may reset
                # its keep-alive connection before the next request line; a
                # server that is only a test stand-in just drops it quietly.
                try:
                    super().handle_one_request()
                except OSError:
                    self.close_connection = True

            def _handle(self) -> None:
                try:
                    self._respond()
                except OSError:
                    return  # the client went away (stopped or timed out)

            def _respond(self) -> None:
                length = int(self.headers.get("content-length", "0") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    SeenRequest(
                        self.command,
                        self.path,
                        {key.lower(): value for key, value in self.headers.items()},
                        body,
                    )
                )
                route = outer.routes.get(self.path)
                if route is None:
                    self._send(404, b"no route", "text/plain")
                    return
                route.hit.set()
                if route.delay:
                    time.sleep(route.delay)
                payload = route.body
                headers = dict(route.headers)
                if route.gzip:
                    payload = gzip.compress(payload)
                    headers["Content-Encoding"] = "gzip"
                if route.drip:
                    self.send_response(route.status)
                    self.send_header("Content-Type", route.ctype or "application/octet-stream")
                    self.send_header("Content-Length", str(max(len(payload), 1)))
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    # One byte per tick until the body or the drip window ends.
                    ticks = int(route.drip / 0.2)
                    for index in range(min(ticks, len(payload))):
                        self.wfile.write(payload[index : index + 1])
                        self.wfile.flush()
                        time.sleep(0.2)
                    return
                self._send(route.status, payload, route.ctype, headers)

            def _send(
                self,
                status: int,
                body: bytes,
                ctype: str | None,
                extra: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - http.server API name
                self._handle()

            def do_POST(self) -> None:  # noqa: N802 - http.server API name
                self._handle()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Handlers still sleeping after a client stopped must not hold up teardown.
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self.port = self._server.server_address[1]
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()

    # ---- scripting ---------------------------------------------------------------

    def add(self, path: str, **route: Any) -> Route:
        self.routes[path] = Route(**route)
        return self.routes[path]

    def json_route(self, path: str, payload: Any, **route: Any) -> Route:
        return self.add(path, body=json.dumps(payload).encode("utf-8"), **route)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        return self.base + path

    def seen(self, path: str) -> list[SeenRequest]:
        return [request for request in self.requests if request.path == path]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def wait_hit(self, path: str, *, timeout: float = 10.0) -> None:
        """Block until a request for ``path`` reaches the server."""
        route = self.routes[path]
        assert route.hit.wait(timeout), f"no request reached {path} within {timeout}s"
