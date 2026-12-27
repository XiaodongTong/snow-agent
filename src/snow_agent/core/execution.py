"""Execution Core dispatch: the single entry point for command execution.

Frontends (CLI, Command reuse, Job runner) call :func:`execute` with an
:class:`ExecutionRequest` and get an :class:`ExecutionResult`.
"""

from __future__ import annotations

from .local_exec import LocalExecutor
from .models import ExecutionRequest, ExecutionResult


def execute(
    request: ExecutionRequest,
    *,
    capture: bool = True,
) -> ExecutionResult:
    """Run one request on this machine."""
    return LocalExecutor().execute(request, capture=capture)
