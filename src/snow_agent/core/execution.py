"""Execution Core dispatch: the single entry point for command execution.

The job runner submits an :class:`ExecutionRequest` and receives an :class:`ExecutionResult`.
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
