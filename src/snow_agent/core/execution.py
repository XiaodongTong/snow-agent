"""Execution Core dispatch: one entry point for local and remote execution.

Frontends (CLI, Command reuse, future Job/Task/TUI) call :func:`execute` with
an :class:`ExecutionRequest` and get an :class:`ExecutionResult`; the choice
of executor and host resolution stay internal. Requests are never retried or
replayed.
"""

from __future__ import annotations

from .config import ConfigStore
from .errors import SnowError
from .local_exec import LocalExecutor
from .models import ExecutionRequest, ExecutionResult, result_from_error
from .ssh_exec import SshExecutor


def execute(
    request: ExecutionRequest,
    *,
    capture: bool = True,
    store: ConfigStore | None = None,
) -> ExecutionResult:
    """Run one request on ``local`` or a registered SSH host."""
    if request.host == "local":
        return LocalExecutor().execute(request, capture=capture)
    effective_store = store or ConfigStore()
    try:
        hosts = {host.name: host for host in effective_store.load().hosts}
    except SnowError as err:
        return result_from_error(request.host, err)
    host = hosts.get(request.host)
    if host is None:
        return result_from_error(
            request.host,
            SnowError(
                "host_not_found",
                f"Host {request.host!r} is not registered.",
                next_steps=(
                    "Run 'snow-agent host list' to see registered hosts.",
                    "Register it with 'snow-agent host add <alias> --ssh DESTINATION'.",
                ),
            ),
        )
    return SshExecutor(host).execute(request, capture=capture)
