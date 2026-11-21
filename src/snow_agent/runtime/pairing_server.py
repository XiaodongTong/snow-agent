"""The daemon's LAN HTTP listener: pairing pages and the paired RPC endpoint.

Endpoint map (everything not listed answers a uniform 404):

- ``POST /v1/pair/initiate``  caller starts a pairing; needs the pairing
  header (a cross-origin webpage cannot set it silently). The caller IP is
  captured from this very connection.
- ``GET  /pair/<code>``       the confirmation page; the confirm/deny buttons
  only work from the callee's own browser (loopback).
- ``POST /pair/<code>/confirm|deny``  loopback + pairing header; confirm mints
  the credential and persists the pairing.
- ``POST /v1/pair/status``    the caller polls; hands the credential out once.
- ``POST /v1/rpc``            paired calls: a valid credential from its own
  whitelisted IP, restricted to the delegation/task operation set.

Unauthorized requests all see the same 404, so an unpaired device learns
nothing about what runs here. The Host header must be an IP literal or
``localhost`` to close the DNS-rebinding path into the loopback page.
"""

from __future__ import annotations

import ipaddress
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from ..core import logutil
from ..core.errors import SnowError
from ..core.pairing import (
    PAIRING_HEADER,
    PairingRegistry,
    PairingStore,
    render_pairing_invalid_page,
    render_pairing_page,
)
from ..core.task_transport import REMOTE_OPS, dispatch_rpc_request

_MAX_RPC_BODY_BYTES = 2 * 1024 * 1024
_MAX_PAIR_BODY_BYTES = 8 * 1024

_NO_INFO_BODY = b'{"error":"not found"}\n'


def _is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def _host_header_is_origin(handler: BaseHTTPRequestHandler) -> bool:
    """The Host header must be an IP literal or localhost (rebinding guard)."""
    host = handler.headers.get("Host", "")
    hostname = host.split(":", 1)[0].strip("[]") if host else ""
    if hostname == "localhost":
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


class PairingHandler(BaseHTTPRequestHandler):
    """One request against the listener; the server object carries the state."""

    protocol_version = "HTTP/1.1"
    server_version = "snow-agent"
    timeout = 30

    # ---- plumbing ---------------------------------------------------------

    @property
    def registry(self) -> PairingRegistry:
        return self.server.registry  # type: ignore[attr-defined]

    @property
    def pairings(self) -> PairingStore:
        return self.server.pairings  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Request paths carry one-time pairing codes; log the method only.
        logutil.log_event("pairing_http", method=getattr(self, "command", "?"))

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._respond(status, body, "application/json; charset=utf-8")

    def _no_info(self) -> None:
        """The uniform answer for anything unauthorized or unknown."""
        self._respond(404, _NO_INFO_BODY, "application/json")

    def _error(self, status: int, err: SnowError) -> None:
        self._json(status, {"schema_version": 1, "ok": False, "error": err.to_dict()})

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _consume_body(self, limit: int) -> bytes:
        """Read the request body, or mark the connection unclean and give up.

        An over-limit body is not drained; the connection is closed instead so
        leftover bytes can never corrupt a following keep-alive request.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        if length > limit:
            self.close_connection = True
            return b""
        data = self.rfile.read(length)
        if not data or len(data) < length:
            self.close_connection = True
            return b""
        return data

    @staticmethod
    def _parse_json_object(raw: bytes) -> dict[str, Any] | None:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    # ---- routing ----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        if not _host_header_is_origin(self):
            return self._no_info()
        path = urlsplit(self.path).path
        if path.startswith("/pair/"):
            code = path[len("/pair/"):]
            if code and "/" not in code:
                return self._serve_pairing_page(code)
        self._no_info()

    def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        if not _host_header_is_origin(self):
            self.close_connection = True
            return self._no_info()
        path = urlsplit(self.path).path.rstrip("/")
        if path == "/v1/pair/initiate":
            return self._serve_initiate()
        if path == "/v1/pair/status":
            return self._serve_status()
        if path.startswith("/pair/") and path.endswith(("/confirm", "/deny")):
            code, _, action = path[len("/pair/"):].rpartition("/")
            if code and "/" not in code:
                return self._serve_decide(code, action)
        if path == "/v1/rpc":
            return self._serve_rpc()
        self.close_connection = True  # the body stays unread
        self._no_info()

    # ---- pairing endpoints --------------------------------------------------

    def _serve_initiate(self) -> None:
        if self.headers.get(PAIRING_HEADER) != "1":
            self.close_connection = True
            return self._no_info()
        payload = self._parse_json_object(self._consume_body(_MAX_PAIR_BODY_BYTES))
        name = payload.get("name") if payload is not None else None
        if not isinstance(name, str):
            return self._error(
                400,
                SnowError(
                    "rpc_request_invalid", "The pairing request is malformed."
                ),
            )
        try:
            entry = self.registry.create(name, self._client_ip())
        except SnowError as err:
            return self._error(400, err)
        self._json(
            200,
            {
                "schema_version": 1,
                "ok": True,
                "pairing_code": entry.code,
                "caller_ip": entry.caller_ip,
                "expires_in": round(self.registry.ttl_s, 3),
                "confirm_path": f"/pair/{entry.code}",
            },
        )

    def _serve_pairing_page(self, code: str) -> None:
        entry = self.registry.lookup(code)
        if entry is None:
            body = render_pairing_invalid_page("配对码无效、已使用或已过期。")
            return self._respond(404, body, "text/html; charset=utf-8")
        if entry.state != "pending":
            body = render_pairing_invalid_page("该配对码已使用。")
            return self._respond(404, body, "text/html; charset=utf-8")
        loopback = _is_loopback(self._client_ip())
        body = render_pairing_page(entry, loopback=loopback)
        self._respond(200, body, "text/html; charset=utf-8")

    def _serve_decide(self, code: str, action: str) -> None:
        if self.headers.get(PAIRING_HEADER) != "1":
            self.close_connection = True
            return self._no_info()
        if not _is_loopback(self._client_ip()):
            self._consume_body(_MAX_PAIR_BODY_BYTES)
            return self._error(
                403,
                SnowError(
                    "pairing_confirm_local_only",
                    "Pairing can only be confirmed from the listening device itself.",
                    next_steps=(
                        "Open the pairing link in a browser on the target device.",
                    ),
                ),
            )
        self._consume_body(_MAX_PAIR_BODY_BYTES)
        try:
            if action == "confirm":
                pending = self.registry.lookup(code)
                if pending is None:
                    raise SnowError(
                        "pairing_code_invalid",
                        "The pairing code is unknown, used or expired.",
                        next_steps=(
                            "Start a new pairing with 'snow-agent host pair'.",
                        ),
                    )

                def mint() -> str:
                    # Runs under the registry lock: the pairing is persisted
                    # and the pending entry receives the same credential
                    # atomically, so a concurrent status poll can never see
                    # a confirmed entry without its token.
                    return self.pairings.confirm(pending.name, pending.caller_ip)

                self.registry.confirm(code, mint=mint)
            else:
                self.registry.deny(code)
        except SnowError as err:
            return self._error(403, err)
        self._json(200, {"schema_version": 1, "ok": True})

    def _serve_status(self) -> None:
        if self.headers.get(PAIRING_HEADER) != "1":
            self.close_connection = True
            return self._no_info()
        payload = self._parse_json_object(self._consume_body(_MAX_PAIR_BODY_BYTES))
        code = payload.get("code") if payload is not None else None
        if not isinstance(code, str):
            return self._error(
                400,
                SnowError(
                    "rpc_request_invalid",
                    "The pairing status request is malformed.",
                ),
            )
        self._json(200, {"schema_version": 1, "ok": True, **self.registry.status(code)})

    # ---- paired RPC -----------------------------------------------------------

    def _serve_rpc(self) -> None:
        authorization = self.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            self.close_connection = True
            return self._no_info()
        token = authorization[len("Bearer "):].strip()
        if not token:
            self.close_connection = True
            return self._no_info()
        pairing = self.pairings.authorize(token)
        if pairing is None:
            self.close_connection = True
            return self._no_info()
        source_ip = self._client_ip()
        if pairing.ip != source_ip:
            self._consume_body(_MAX_RPC_BODY_BYTES)
            return self._error(
                403,
                SnowError(
                    "pairing_ip_changed",
                    "This device's address changed since pairing; the credential"
                    " is bound to the paired IP.",
                    next_steps=(
                        "Run 'snow-agent host pair <address> <name>' again from"
                        " the calling device, and confirm it on the target device.",
                        "The old pairing is replaced by the new one.",
                    ),
                ),
            )
        request = self._parse_json_object(self._consume_body(_MAX_RPC_BODY_BYTES))
        op = request.get("op") if request is not None else None
        response = dispatch_rpc_request(request, allowed_ops=REMOTE_OPS)
        logutil.log_event("pairing_rpc", pairing=pairing.name, op=op)
        self._json(200, response)


class PairingHTTPServer(ThreadingHTTPServer):
    """Threading listener carrying the pairing state on the server object."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        registry: PairingRegistry,
        pairings: PairingStore,
    ) -> None:
        self.registry = registry
        self.pairings = pairings
        super().__init__(address, PairingHandler)


def start_listener(port: int) -> PairingHTTPServer:
    """Bind the listener on every interface; raises OSError when taken.

    The store is re-read per request, so a ``host unpair`` from the CLI
    rejects that device's very next call without restarting anything.
    """
    server = PairingHTTPServer(("0.0.0.0", port), PairingRegistry(), PairingStore())
    thread = threading.Thread(
        target=server.serve_forever, name="snow-pairing", daemon=True
    )
    thread.start()
    return server
