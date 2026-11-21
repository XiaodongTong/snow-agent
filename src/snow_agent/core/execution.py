"""Execution Core dispatch: the single entry point for command execution.

Frontends (CLI, Command reuse) call :func:`execute` with an
:class:`ExecutionRequest` and get an :class:`ExecutionResult`. Execution is
local-only: the removed SSH transport took cross-device command execution
with it, so any non-local host resolves to a structured, actionable error —
legacy SSH records guide the user to re-pair, paired devices to delegation.
"""

from __future__ import annotations

from .config import ConfigStore
from .errors import SnowError
from .local_exec import LocalExecutor
from .models import ExecutionRequest, ExecutionResult, result_from_error


def _rebind_pairing_steps(name: str) -> tuple[str, ...]:
    return (
        "On the target device start the listener:"
        " 'snow-agent daemon start --port <port>'.",
        f"Then pair from here: 'snow-agent host pair http://<target-ip>:<port> {name}'.",
    )


def execute(
    request: ExecutionRequest,
    *,
    capture: bool = True,
    store: ConfigStore | None = None,
) -> ExecutionResult:
    """Run one request locally; a non-local host is rejected structurally."""
    if request.host == "local":
        return LocalExecutor().execute(request, capture=capture)
    effective_store = store or ConfigStore()
    try:
        found = next(
            (host for host in effective_store.load().hosts if host.name == request.host),
            None,
        )
    except SnowError as err:
        return result_from_error(request.host, err)
    if found is None:
        return result_from_error(
            request.host,
            SnowError(
                "host_not_found",
                f"Host {request.host!r} is not registered.",
                next_steps=(
                    "Run 'snow-agent host list' to see registered devices.",
                    "Pair one with 'snow-agent host pair <address> <name>'.",
                ),
            ),
        )
    if found.transport == "ssh":
        return result_from_error(
            request.host,
            SnowError(
                "ssh_transport_removed",
                f"Host {request.host!r} is a legacy SSH record; SSH cross-device"
                " execution was removed.",
                next_steps=_rebind_pairing_steps(request.host),
            ),
        )
    return result_from_error(
        request.host,
        SnowError(
            "remote_exec_unsupported",
            "Cross-device command execution is not available; a pairing serves"
            " delegation and task operations only.",
            next_steps=(
                f"Use 'snow-agent delegate submit --host {request.host} ...'"
                " for work on that device.",
                "Run commands on the device itself for anything else.",
            ),
        ),
    )
