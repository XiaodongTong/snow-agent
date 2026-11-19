"""Delegation transport: local dispatch plus SSH short-request forwarding.

Local calls run in-process against the shared core. Remote calls forward one
structured JSON request over the existing SSH execution layer
(``snow-agent _rpc`` reads it from stdin and answers with one JSON object);
the plan text travels as data, never inside a shell command line. Retries
reuse the same request id, and the target deduplicates through the
idempotency store, so a lost response can never create a second task.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import delegation
from .config import ConfigStore
from .errors import SnowError
from .execution import execute
from .model_selection import ModelSelection
from .models import ExecutionRequest
from .task_store import TaskStore, new_request_id

RPC_SCHEMA_VERSION = 1
_OPS = ("submit", "list", "show", "cancel", "resume", "targets", "models")
_RETRYABLE_CODES = {"transport_failed", "execution_unknown", "timeout"}
_MAX_ATTEMPTS = 3
_MAX_RPC_REQUEST_BYTES = 2 * 1024 * 1024


# ---- local dispatch -----------------------------------------------------------


def _require_daemon(store: TaskStore) -> None:
    from ..runtime.daemon import DaemonControl

    if not DaemonControl(store).is_running():
        raise SnowError(
            "daemon_not_running",
            "The task daemon is not running on this device, so the task cannot"
            " be scheduled.",
            next_steps=("Run 'snow-agent daemon start' first.",),
        )


def local_dispatch(op: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute one operation against the local core."""
    store = TaskStore()
    if op == "submit":
        _require_daemon(store)
        return delegation.submit_task(
            cwd=params["cwd"],
            agent=params["agent"],
            input_text=params["task_text"],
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
        )
    if op == "list":
        return {"tasks": delegation.list_tasks(cwd=params.get("cwd"), store=store)}
    if op == "show":
        return delegation.show_task(params["task_id"], store=store)
    if op == "cancel":
        return delegation.cancel_task(params["task_id"], store=store)
    if op == "resume":
        return delegation.resume_task(params["task_id"], store=store)
    if op == "targets":
        return {"targets": delegation.targets(store=store)}
    if op == "models":
        return {"catalog": delegation.model_catalog(params["agent"])}
    raise SnowError("rpc_unknown_op", f"Unknown operation {op!r}.")


# ---- client side ---------------------------------------------------------------


def _rpc_request(op: str, params: dict[str, Any], request_id: str) -> dict[str, Any]:
    return {
        "schema_version": RPC_SCHEMA_VERSION,
        "op": op,
        "request_id": request_id,
        "params": params,
    }


def _parse_rpc_response(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if not text:
        raise SnowError("transport_failed", "The RPC endpoint returned no response.")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as err:
        raise SnowError("transport_failed", "The RPC response was malformed.") from err
    if not isinstance(payload, dict):
        raise SnowError("transport_failed", "The RPC response was malformed.")
    error = payload.get("error")
    if error is not None:
        raise SnowError(
            error.get("code", "rpc_failed"),
            error.get("message", "The remote operation failed."),
            next_steps=tuple(error.get("next_steps") or ()),
            details=error.get("details") or {},
        )
    return payload


def remote_call(
    host: str,
    op: str,
    params: dict[str, Any],
    *,
    request_id: str | None = None,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Route one operation locally or through the SSH RPC forwarder."""
    if host == "local":
        return local_dispatch(op, params)
    if op not in _OPS:
        raise SnowError("rpc_unknown_op", f"Unknown operation {op!r}.")
    effective_request_id = request_id or new_request_id()
    payload = json.dumps(
        _rpc_request(op, params, effective_request_id), ensure_ascii=False
    ).encode("utf-8")
    last_error: SnowError | None = None
    for _attempt in range(_MAX_ATTEMPTS):
        request = ExecutionRequest(
            host=host,
            argv=("snow-agent", "_rpc"),
            stdin=payload,
            timeout=60.0,
        )
        result = execute(request, capture=True, store=store)
        error = result.error or {}
        if error.get("code") in _RETRYABLE_CODES:
            last_error = SnowError(
                error.get("code", "transport_failed"),
                "The RPC request could not be completed; the outcome is unknown.",
                next_steps=(
                    "The same request id is reused on retry, so the target"
                    " deduplicates a persisted submission.",
                ),
            )
            continue
        if result.status == "completed":
            return _parse_rpc_response(result.stdout)
        last_error = SnowError(
            error.get("code", "rpc_failed"),
            error.get("message") or "The remote operation failed.",
            next_steps=tuple(error.get("next_steps") or ()),
        )
        break
    raise last_error or SnowError("transport_failed", "The RPC request failed.")


# ---- server side ----------------------------------------------------------------


def serve_rpc(stdin=sys.stdin, stdout=sys.stdout) -> dict[str, Any]:
    """Read one JSON request, dispatch locally and print one JSON response.

    Returns the response payload (used by tests); printing goes to stdout so
    the SSH transport carries exactly one JSON object.
    """
    try:
        raw = stdin.read(_MAX_RPC_REQUEST_BYTES + 1)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if len(raw) > _MAX_RPC_REQUEST_BYTES:
            raise ValueError("request too large")
        request = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        response: dict[str, Any] = _error_response(
            SnowError("rpc_request_invalid", "The RPC request is not valid JSON.")
        )
        stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        return response
    try:
        if not isinstance(request, dict) or request.get("schema_version") != RPC_SCHEMA_VERSION:
            raise SnowError(
                "rpc_request_invalid",
                "The RPC request must carry schema_version 1.",
            )
        op = request.get("op")
        params = request.get("params") or {}
        if not isinstance(op, str) or not isinstance(params, dict):
            raise SnowError("rpc_request_invalid", "The RPC request is malformed.")
        if op == "submit":
            params = {**params, "request_id": request.get("request_id")}
        payload = local_dispatch(op, params)
        response = {"schema_version": RPC_SCHEMA_VERSION, "ok": True, **payload}
    except SnowError as err:
        response = _error_response(err)
    stdout.write(json.dumps(response, ensure_ascii=False, indent=2) + "\n")
    stdout.flush()
    return response


def _error_response(err: SnowError) -> dict[str, Any]:
    return {
        "schema_version": RPC_SCHEMA_VERSION,
        "ok": False,
        "error": err.to_dict(),
    }
