"""Cooperative stop check for synchronous tools running in a batch worker."""

from collections.abc import Callable
from contextvars import ContextVar

# Installed only in the executor submission's private context. Direct calls
# outside a session have no turn to stop.
stop_requested: ContextVar[Callable[[], bool]] = ContextVar("stop_requested", default=lambda: False)


def tool_cancelled() -> bool:
    return stop_requested.get()()
