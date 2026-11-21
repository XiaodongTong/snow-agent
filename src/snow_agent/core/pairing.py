"""LAN HTTP pairing: one-time codes, long-term credentials and pairings.

Two roles meet here. The callee (the device that listens) keeps confirmed
pairings in :class:`PairingStore` (name, whitelisted caller IP, credential
hash — never the credential itself) and serves one-time pairing codes from
the in-memory :class:`PairingRegistry`. The caller drives the pairing over
HTTP with :func:`initiate_pairing` and :func:`poll_pairing`, and stores the
returned credential in its own host configuration.

Pairing codes are single-use and expire; only the credential handed out once
at confirmation is long-lived, and it is bound to the caller IP observed at
initiation. Both devices in a pairing keep independent records: the callee's
pairing store never names the caller's local alias and vice versa.
"""

from __future__ import annotations

import fcntl
import hashlib
import html
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import (
    CONFIG_DIR_ENV,
    validate_host_name,
    validate_pairing_address,  # re-exported: pairing call sites validate here
)
from .errors import SnowError

SCHEMA_VERSION = 1
PAIRINGS_FILENAME = "pairings.json"
LOCK_FILENAME = "pairings.lock"

# A pairing code lives ten minutes and is consumed by one confirmation.
PAIRING_CODE_TTL_S = 600.0
# Pending codes are unauthenticated state; a small cap keeps the listener cheap.
MAX_PENDING_PAIRINGS = 16

PAIRING_HEADER = "X-Snow-Pairing"
_MAX_PAIR_BODY_BYTES = 8 * 1024
_HTTP_TIMEOUT_S = 10.0


def new_pairing_code() -> str:
    """A one-time pairing code (128 bits, URL-safe)."""
    return secrets.token_urlsafe(16)


def new_credential() -> str:
    """A long-term calling credential (256 bits, URL-safe)."""
    return secrets.token_urlsafe(32)


def hash_credential(token: str) -> str:
    """The stored form of a credential; the plaintext is never persisted."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def lan_addresses() -> list[str]:
    """This machine's LAN IPv4 addresses (loopback excluded).

    The primary routed address comes from a UDP connect (no packets leave the
    machine); the rest from name resolution. Duplicates and loopback are
    dropped, so the result is a stable list to print next to a listening port.
    """
    found: list[str] = []

    def collect(ip: str | None) -> None:
        if not ip or ip in found:
            return
        try:
            if ip.startswith("127.") or ip == "::1" or ":" in ip:
                return  # IPv4 LAN addresses only in this build
            socket.inet_aton(ip)
        except OSError:
            return
        found.append(ip)

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("10.255.255.255", 1))
            collect(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            collect(ip)
    except OSError:
        pass
    if not found:
        collect("127.0.0.1")  # offline machines still get one usable address
    return found


@dataclass
class PairingRecord:
    """One confirmed pairing on the callee."""

    name: str
    ip: str
    token_hash: str
    paired_at: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "ip": self.ip,
            "token_hash": self.token_hash,
            "paired_at": self.paired_at,
        }


class PairingStore:
    """Persistent pairings on the callee, one JSON document under the config dir.

    The credential is stored only as a hash, so the file alone cannot be used
    to call this device. Writes are atomic and flock-serialised; reads see
    either the old or the new document, never a partial one.
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        elif os.environ.get(CONFIG_DIR_ENV):
            self.base_dir = Path(os.environ[CONFIG_DIR_ENV])
        else:
            self.base_dir = Path.home() / ".snow-agent"

    @property
    def pairings_path(self) -> Path:
        return self.base_dir / PAIRINGS_FILENAME

    def _ensure_layout(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.base_dir, 0o700)

    @contextmanager
    def _locked(self):
        self._ensure_layout()
        fd = os.open(self.base_dir / LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read_unlocked(self) -> list[PairingRecord]:
        if not self.pairings_path.exists():
            return []
        try:
            doc = json.loads(self.pairings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            raise SnowError(
                "pairing_store_corrupt",
                f"The pairing store {self.pairings_path} is not valid JSON.",
                next_steps=(
                    "Inspect and repair the file, or remove it and pair again.",
                ),
            ) from err
        records: list[PairingRecord] = []
        for raw in doc.get("pairings", []) if isinstance(doc, dict) else []:
            try:
                records.append(
                    PairingRecord(
                        name=raw["name"],
                        ip=raw["ip"],
                        token_hash=raw["token_hash"],
                        paired_at=raw.get("paired_at", ""),
                    )
                )
            except (KeyError, TypeError) as err:
                raise SnowError(
                    "pairing_store_corrupt",
                    f"The pairing store {self.pairings_path} has a malformed entry.",
                    next_steps=(
                        "Inspect and repair the file, or remove it and pair again.",
                    ),
                ) from err
        return records

    def _write_unlocked(self, records: list[PairingRecord]) -> None:
        payload = (
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "pairings": [record.to_dict() for record in records],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
        tmp = self.pairings_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.pairings_path)

    def list_pairings(self) -> list[dict[str, str]]:
        """All confirmed pairings (public fields only; no credential material)."""
        return [
            {"name": r.name, "ip": r.ip, "paired_at": r.paired_at}
            for r in self._read_unlocked()
        ]

    def confirm(self, name: str, ip: str) -> str:
        """Persist (or replace) the pairing for ``name``; return the credential."""
        validate_host_name(name)
        token = new_credential()
        record = PairingRecord(
            name=name,
            ip=ip,
            token_hash=hash_credential(token),
            paired_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        with self._locked():
            records = [r for r in self._read_unlocked() if r.name != name]
            records.append(record)
            self._write_unlocked(records)
        return token

    def remove(self, name: str) -> dict[str, str]:
        with self._locked():
            records = self._read_unlocked()
            remaining = [r for r in records if r.name != name]
            if len(remaining) == len(records):
                raise SnowError(
                    "pairing_not_found",
                    f"No device paired as {name!r} on this machine.",
                    next_steps=("Run 'snow-agent host paired' to see paired devices.",),
                )
            self._write_unlocked(remaining)
        return {"removed": name}

    def authorize(self, token: str) -> PairingRecord | None:
        """The pairing this credential belongs to, or None when unknown.

        The source IP is deliberately not checked here: an unknown credential
        must stay indistinguishable from no service at all, while a known one
        called from the wrong IP gets the explicit re-pair guidance.
        """
        import hmac

        digest = hash_credential(token)
        for record in self._read_unlocked():
            if hmac.compare_digest(record.token_hash, digest):
                return record
        return None


@dataclass
class PendingPairing:
    """One in-flight pairing on the listener (never persisted)."""

    code: str
    name: str
    caller_ip: str
    expires_at: float
    state: str = "pending"  # pending | confirmed | denied
    token: str | None = None
    token_delivered: bool = False


class PairingRegistry:
    """Thread-safe registry of one-time pairing codes for the listener."""

    def __init__(
        self,
        *,
        ttl_s: float = PAIRING_CODE_TTL_S,
        max_pending: int = MAX_PENDING_PAIRINGS,
        clock: Any = time.monotonic,
    ) -> None:
        self.ttl_s = ttl_s
        self._max_pending = max_pending
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, PendingPairing] = {}

    def _purge_expired(self) -> None:
        now = self._clock()
        for code in [
            code
            for code, entry in self._entries.items()
            if now >= entry.expires_at and entry.state != "confirmed"
        ]:
            del self._entries[code]
        for code in [
            code
            for code, entry in self._entries.items()
            if entry.token_delivered
        ]:
            del self._entries[code]

    def create(self, name: str, caller_ip: str) -> PendingPairing:
        validate_host_name(name)
        with self._lock:
            self._purge_expired()
            live = [e for e in self._entries.values() if e.state == "pending"]
            if len(live) >= self._max_pending:
                raise SnowError(
                    "pairing_busy",
                    "Too many pairings are waiting for confirmation.",
                    next_steps=(
                        "Retry after confirming or letting the pending ones expire.",
                    ),
                )
            entry = PendingPairing(
                code=new_pairing_code(),
                name=name,
                caller_ip=caller_ip,
                expires_at=self._clock() + self.ttl_s,
            )
            self._entries[entry.code] = entry
            return entry

    def lookup(self, code: str) -> PendingPairing | None:
        with self._lock:
            self._purge_expired()
            return self._entries.get(code)

    def confirm(
        self, code: str, mint: Any = None
    ) -> PendingPairing:
        """Mark confirmed; ``mint`` (run under the lock) supplies the credential.

        The listener passes the pairing-store writer here so the persisted
        hash and the pending entry's hand-out token are the same secret, and
        a concurrent status poll can never observe one without the other.
        """
        with self._lock:
            entry = self._entries.get(code)
            if entry is None or self._clock() >= entry.expires_at:
                raise SnowError(
                    "pairing_code_invalid",
                    "The pairing code is unknown, used or expired.",
                    next_steps=("Start a new pairing with 'snow-agent host pair'.",),
                )
            if entry.state != "pending":
                raise SnowError(
                    "pairing_code_invalid",
                    "The pairing code was already used.",
                    next_steps=("Start a new pairing with 'snow-agent host pair'.",),
                )
            entry.token = mint() if mint is not None else new_credential()
            entry.state = "confirmed"
            return entry

    def deny(self, code: str) -> PendingPairing:
        with self._lock:
            entry = self._entries.get(code)
            if entry is None or self._clock() >= entry.expires_at:
                raise SnowError(
                    "pairing_code_invalid",
                    "The pairing code is unknown, used or expired.",
                    next_steps=("Start a new pairing with 'snow-agent host pair'.",),
                )
            if entry.state == "pending":
                entry.state = "denied"
            return entry

    def status(self, code: str) -> dict[str, Any]:
        """The caller-facing status; hands the credential out exactly once."""
        with self._lock:
            self._purge_expired()
            entry = self._entries.get(code)
            if entry is None:
                return {"status": "expired"}
            if entry.state == "pending":
                return {
                    "status": "pending",
                    "name": entry.name,
                    "expires_in": max(0.0, entry.expires_at - self._clock()),
                }
            if entry.state == "denied":
                return {"status": "denied", "name": entry.name}
            entry.token_delivered = True
            return {
                "status": "confirmed",
                "name": entry.name,
                "token": entry.token,
                "paired_ip": entry.caller_ip,
            }


# ---- pairing web page -----------------------------------------------------------


def _page(title: str, body: str) -> bytes:
    doc = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>"
        "body{font-family:system-ui,sans-serif;max-width:34rem;margin:3rem auto;"
        "padding:0 1rem;color:#111}h1{font-size:1.3rem}"
        ".card{border:1px solid #ccc;border-radius:8px;padding:1rem;margin:1rem 0}"
        "dl{margin:0}dt{font-weight:600;margin-top:.6rem}dd{margin:0}"
        "button{font-size:1rem;padding:.5rem 1.2rem;margin:1rem .5rem 0 0;"
        "border-radius:6px;border:1px solid #888;cursor:pointer}"
        "#ok{background:#060;color:#fff}#no{background:#fff;color:#111}"
        "#result{margin-top:1rem;font-weight:600}"
        "</style></head><body>"
        f"<h1>{html.escape(title)}</h1>{body}</body></html>"
    )
    return doc.encode("utf-8")


def render_pairing_page(entry: PendingPairing, *, loopback: bool) -> bytes:
    """The confirmation page; only the callee's own browser gets the buttons."""
    facts = (
        f"<div class=\"card\"><dl>"
        f"<dt>调用方名称</dt><dd>{html.escape(entry.name)}</dd>"
        f"<dt>将加白的调用方 IP</dt><dd>{html.escape(entry.caller_ip)}</dd>"
        f"</dl></div>"
    )
    if not loopback:
        body = (
            facts
            + "<div class=\"card\"><p>确认操作只能在<b>被调用方本机</b>的浏览器中进行。"
            "请在目标设备上打开本页面后点击确认。</p></div>"
        )
        return _page("snow-agent 配对请求", body)
    script = (
        "<script>\n"
        "async function decide(kind){\n"
        "  const result = document.getElementById('result');\n"
        "  result.textContent = '处理中…';\n"
        "  try {\n"
        "    const resp = await fetch(location.pathname + '/' + kind, {\n"
        "      method: 'POST',\n"
        f"      headers: {{'{PAIRING_HEADER}': '1'}},\n"
        "    });\n"
        "    const data = await resp.json().catch(() => ({}));\n"
        "    if (resp.ok) {\n"
        "      result.textContent = kind === 'confirm' ? '已确认配对。' : '已拒绝配对。';\n"
        "      document.getElementById('buttons').remove();\n"
        "    } else {\n"
        "      result.textContent = (data.error && data.error.message)"
        " || '操作失败，配对码可能已使用或过期。';\n"
        "    }\n"
        "  } catch (e) {\n"
        "    result.textContent = '请求失败：' + e;\n"
        "  }\n"
        "}\n"
        "</script>"
    )
    body = (
        facts
        + "<div id=\"buttons\"><p>确认后，该设备将获得调用本机委派与任务能力的长期凭据。</p>"
        "<button id=\"ok\" onclick=\"decide('confirm')\">确认配对</button>"
        "<button id=\"no\" onclick=\"decide('deny')\">拒绝</button></div>"
        "<p id=\"result\"></p>"
        + script
    )
    return _page("snow-agent 配对请求", body)


def render_pairing_invalid_page(reason: str) -> bytes:
    return _page(
        "snow-agent 配对",
        f"<div class=\"card\"><p>{html.escape(reason)}</p>"
        "<p>请在调用方重新执行 'snow-agent host pair' 发起新的配对。</p></div>",
    )


# ---- caller-side HTTP client ------------------------------------------------------


def _post_json(address: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST one JSON object with the pairing header; return the parsed reply."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body) > _MAX_PAIR_BODY_BYTES:
        raise SnowError(
            "invalid_arguments", "The pairing request payload is too large."
        )
    request = urllib.request.Request(
        address.rstrip("/") + path,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", PAIRING_HEADER: "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_S) as response:
            return _decode_response(response.read())
    except urllib.error.HTTPError as err:
        try:
            payload_out = _decode_response(err.read())
        except SnowError:
            raise
        except Exception:  # noqa: BLE001 - body is not JSON; report transport-level
            raise SnowError(
                "pairing_unreachable",
                f"The pairing endpoint at {address} answered HTTP {err.code}.",
                next_steps=_UNREACHABLE_STEPS,
            ) from err
        error = payload_out.get("error")
        if isinstance(error, dict):
            raise SnowError(
                error.get("code", "pairing_failed"),
                error.get("message", "The pairing request was rejected."),
                next_steps=tuple(error.get("next_steps") or ()),
            ) from err
        raise SnowError(
            "pairing_unreachable",
            f"The pairing endpoint at {address} answered HTTP {err.code}.",
            next_steps=_UNREACHABLE_STEPS,
        ) from err
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        raise SnowError(
            "pairing_unreachable",
            f"The pairing endpoint at {address} could not be reached.",
            next_steps=_UNREACHABLE_STEPS,
            details={"reason": str(err)},
        ) from err


_UNREACHABLE_STEPS = (
    "Check the target device is on the same network and its daemon is"
    " running with a port: 'snow-agent daemon start --port <port>'.",
    "Verify the address matches what the target device printed at startup.",
)


def _decode_response(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "pairing_unreachable",
            "The pairing endpoint returned a malformed response.",
            next_steps=_UNREACHABLE_STEPS,
        ) from err
    if not isinstance(payload, dict):
        raise SnowError(
            "pairing_unreachable",
            "The pairing endpoint returned a malformed response.",
            next_steps=_UNREACHABLE_STEPS,
        )
    return payload


def initiate_pairing(address: str, name: str) -> dict[str, Any]:
    """Ask the listener at ``address`` for a one-time pairing code."""
    validate_pairing_address(address)
    reply = _post_json(
        address, "/v1/pair/initiate", {"schema_version": SCHEMA_VERSION, "name": name}
    )
    if not reply.get("ok"):
        error = reply.get("error") or {}
        raise SnowError(
            error.get("code", "pairing_failed"),
            error.get("message", "The pairing request was rejected."),
            next_steps=tuple(error.get("next_steps") or ()),
        )
    return reply


def poll_pairing(address: str, code: str) -> dict[str, Any]:
    """Poll the pairing status; a confirmed reply carries the credential once."""
    reply = _post_json(
        address, "/v1/pair/status", {"schema_version": SCHEMA_VERSION, "code": code}
    )
    if not reply.get("ok"):
        error = reply.get("error") or {}
        raise SnowError(
            error.get("code", "pairing_failed"),
            error.get("message", "The pairing status request was rejected."),
            next_steps=tuple(error.get("next_steps") or ()),
        )
    return reply
