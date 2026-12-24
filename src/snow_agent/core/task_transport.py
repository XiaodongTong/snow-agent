"""Delegation transport: local dispatch plus paired HTTP short-request forwarding.

Local calls run in-process against the shared core. Remote calls POST one
structured JSON request to the paired device's listener (``POST /v1/rpc``)
with the pairing credential; the plan text travels as request data, never
inside a shell command line. Retries reuse the same request id, and the
target deduplicates through the idempotency store, so a lost response can
never create a second task. A paired connection serves the delegation and
task operations only; ``exec`` and ``command`` never leave this machine.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from . import delegation
from .config import ConfigStore, HostConfig
from .errors import SnowError
from .model_selection import ModelSelection
from .task_store import new_request_id

RPC_SCHEMA_VERSION = 1
# What a paired (remote) connection may execute: the delegation/task surface.
REMOTE_OPS = ("submit", "targets", "list", "show", "append", "cancel", "resume", "pause", "delete")
# The local CLI additionally serves the model catalog locally.
ALL_OPS = REMOTE_OPS + ("models",)
_MAX_ATTEMPTS = 3
_MAX_RPC_REQUEST_BYTES = 2 * 1024 * 1024
_RPC_TIMEOUT_S = 60.0


# ---- local dispatch -----------------------------------------------------------


def _require_daemon(store) -> None:
    from .daemon_state import running_pid

    if running_pid(store.base_dir) is None:
        raise SnowError(
            "daemon_not_running",
            "The task daemon is not running on this device, so the task cannot"
            " be scheduled.",
            next_steps=("Run 'snow-agent daemon start' first.",),
        )


def local_dispatch(op: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute one operation against the local core."""
    from .task_store import TaskStore

    store = TaskStore()
    if op == "submit":
        _require_daemon(store)
        return delegation.submit_task(
            cwd=params["cwd"],
            agent=params["agent"],
            input_text=params["task_text"],
            # Older callers predate the title field and send none; the task
            # is accepted with a NULL title either way.
            title=params.get("title"),
            workflow=params.get("workflow"),
            idempotency_key=params.get("idempotency_key"),
            selection=ModelSelection.from_params(
                provider=params.get("provider"),
                model=params.get("model"),
                reasoning=params.get("reasoning"),
                fast=bool(params.get("fast")),
            ),
            request_id=params.get("request_id") or new_request_id(),
            store=store,
            source_path=params.get("source_path"),
            deliver_from=params.get("deliver_from"),
        )
    if op == "list":
        result = delegation.list_tasks(
            cwd=params.get("cwd"),
            limit=params.get("limit"),
            cursor=params.get("cursor"),
            view=params.get("type") or "queue",
            store=store,
        )
        return {
            "tasks": result["tasks"],
            "pagination": result["pagination"],
            "type": result["type"],
        }
    if op == "show":
        return delegation.show_task(params["task_id"], store=store)
    if op == "append":
        from .task_addenda import append_instruction

        return append_instruction(
            store, params["task_id"], params.get("message"), request_id=params.get("request_id"),
        )
    if op == "cancel":
        return delegation.cancel_task(params["task_id"], store=store)
    if op == "resume":
        return delegation.resume_task(
            params["task_id"], store=store, deliver_from=params.get("deliver_from"),
        )
    if op == "pause":
        return delegation.pause_task(params["task_id"], store=store)
    if op == "delete":
        return delegation.delete_task(params["task_id"], store=store)
    if op == "targets":
        return {"targets": delegation.targets(store=store)}
    if op == "models":
        return {"catalog": delegation.model_catalog(params["agent"])}
    raise SnowError("rpc_unknown_op", f"Unknown operation {op!r}.")


# ---- request validation (shared by the listener) ---------------------------------


def dispatch_rpc_request(
    request: object, *, allowed_ops: tuple[str, ...]
) -> dict[str, Any]:
    """Validate one decoded RPC request and dispatch it locally.

    Returns the response envelope (never raises): business and protocol
    failures both become ``ok: false`` with the structured error inside, the
    same shape the previous stdin transport used.
    """
    try:
        if not isinstance(request, dict) or request.get(
            "schema_version"
        ) != RPC_SCHEMA_VERSION:
            raise SnowError(
                "rpc_request_invalid",
                "The RPC request must carry schema_version 1.",
            )
        op = request.get("op")
        params = request.get("params") or {}
        if not isinstance(op, str) or not isinstance(params, dict):
            raise SnowError("rpc_request_invalid", "The RPC request is malformed.")
        if op not in allowed_ops:
            raise SnowError(
                "rpc_op_not_allowed",
                f"Operation {op!r} is not served over this connection; paired"
                " devices expose delegation and task operations only.",
                next_steps=(
                    "Run the operation on the device itself,"
                    " or use one of: " + ", ".join(allowed_ops) + ".",
                ),
            )
        if op in ("submit", "append"):
            params = {**params, "request_id": request.get("request_id")}
        try:
            payload = local_dispatch(op, params)
        except SnowError:
            raise
        except Exception as err:  # noqa: BLE001 - the channel must answer, not die
            raise SnowError(
                "rpc_internal_error",
                "The operation failed unexpectedly on the execution device.",
                next_steps=("Check the daemon log on the execution device.",),
                details={"reason": type(err).__name__},
            ) from err
        return {"schema_version": RPC_SCHEMA_VERSION, "ok": True, **payload}
    except SnowError as err:
        return {
            "schema_version": RPC_SCHEMA_VERSION,
            "ok": False,
            "error": err.to_dict(),
        }


def rpc_request_bytes(op: str, params: dict[str, Any], request_id: str) -> bytes:
    """Encode one request; the caller may inspect the size before sending."""
    return json.dumps(
        {
            "schema_version": RPC_SCHEMA_VERSION,
            "op": op,
            "request_id": request_id,
            "params": params,
        },
        ensure_ascii=False,
    ).encode("utf-8")


# ---- client side ---------------------------------------------------------------


def _parse_rpc_response(raw: bytes) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise SnowError("transport_failed", "The RPC endpoint returned no response.")
    try:
        payload = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError("transport_failed", "The RPC response was malformed.") from err
    if not isinstance(payload, dict):
        raise SnowError("transport_failed", "The RPC response was malformed.")
    return payload


def _raise_from_envelope(payload: dict[str, Any]) -> None:
    error = payload.get("error")
    if error is not None:
        raise SnowError(
            error.get("code", "rpc_failed"),
            error.get("message", "The remote operation failed."),
            next_steps=tuple(error.get("next_steps") or ()),
            details=error.get("details") or {},
        )


def _resolve_remote_host(host: str, store: ConfigStore | None) -> HostConfig:
    effective_store = store or ConfigStore()
    found = next(
        (item for item in effective_store.load().hosts if item.name == host), None
    )
    if found is None:
        raise SnowError(
            "host_not_found",
            f"Host {host!r} is not registered.",
            next_steps=(
                "Run 'snow-agent host list' to see registered devices.",
                "Pair one with 'snow-agent host pair <address> <name>'.",
            ),
        )
    if found.transport == "ssh":
        raise SnowError(
            "ssh_transport_removed",
            f"Host {host!r} is a legacy SSH record; SSH cross-device calls were"
            " removed.",
            next_steps=(
                "On the target device start the listener:"
                " 'snow-agent daemon start --port <port>'.",
                "Then pair from here:"
                f" 'snow-agent host pair http://<target-ip>:<port> {host}'.",
                "The new pairing replaces the old record.",
            ),
        )
    if found.transport != "http" or not found.address or not found.token:
        raise SnowError(
            "host_not_found",
            f"Host {host!r} has no usable pairing.",
            next_steps=(
                f"Re-pair it with 'snow-agent host pair <address> {host}'.",
            ),
        )
    return found


def _post_rpc(address: str, token: str, payload: bytes) -> dict[str, Any]:
    """One POST; connection failures surface as ``daemon_unreachable``."""
    request = urllib.request.Request(
        address.rstrip("/") + "/v1/rpc",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_RPC_TIMEOUT_S) as response:
            return _parse_rpc_response(response.read())
    except urllib.error.HTTPError as err:
        body = err.read()
        try:
            envelope = _parse_rpc_response(body)
        except SnowError:
            envelope = None
        if err.code == 404:
            # The listener's uniform answer: no service for this request.
            # A caller holding a real credential most likely lost its pairing.
            raise SnowError(
                "pairing_rejected",
                "The paired device did not serve the request; its pairing for"
                " this device may have been removed.",
                next_steps=(
                    "Run 'snow-agent host pair <address> <name>' again and"
                    " confirm it on the target device.",
                ),
            ) from err
        if envelope is not None:
            return envelope
        raise SnowError(
            "transport_failed",
            f"The paired endpoint answered HTTP {err.code}.",
        ) from err
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        raise SnowError(
            "daemon_unreachable",
            "The paired device's daemon could not be reached.",
            next_steps=(
                "Check the target device still runs its daemon with the paired"
                " address and port: 'snow-agent daemon status' there.",
                "If the address or port changed, pair again with"
                " 'snow-agent host pair'.",
            ),
            details={"reason": str(err)},
        ) from err


def remote_call(
    host: str,
    op: str,
    params: dict[str, Any],
    *,
    request_id: str | None = None,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Route one operation locally or to the paired device over HTTP."""
    if host == "local":
        if op not in ALL_OPS:
            raise SnowError("rpc_unknown_op", f"Unknown operation {op!r}.")
        return local_dispatch(op, params)
    if op not in REMOTE_OPS:
        raise SnowError(
            "rpc_op_not_allowed",
            f"Operation {op!r} is not available for a paired device; pairings"
            " serve delegation and task operations only.",
            next_steps=(
                "Query the model catalog on the device itself:"
                " 'snow-agent delegate models --agent AGENT'.",
            ),
        )
    target = _resolve_remote_host(host, store)
    effective_request_id = request_id or new_request_id()
    payload = rpc_request_bytes(op, params, effective_request_id)
    if len(payload) > _MAX_RPC_REQUEST_BYTES:
        raise SnowError(
            "invalid_task_input",
            "The request payload exceeds the 2 MiB transport limit.",
        )
    last_error: SnowError | None = None
    for _attempt in range(_MAX_ATTEMPTS):
        try:
            envelope = _post_rpc(target.address, target.token, payload)
        except SnowError as err:
            # An unreachable or 5xx-failing endpoint leaves the outcome
            # unknown; the same request id is retried so a persisted
            # submission is deduplicated, never duplicated.
            last_error = err
            continue
        _raise_from_envelope(envelope)
        return envelope
    raise last_error or SnowError("transport_failed", "The RPC request failed.")
