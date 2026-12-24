"""The control-flow signals of the task worker's stage machine.

The worker and its stage mixins raise these instead of returning sentinel
values: a persisted stop request, and a blocked end state with a structured
reason. They live apart from ``worker`` so a mixin module can raise them
without importing the worker that mixes it in.
"""

from __future__ import annotations

from typing import Any


class AddendumRound(Exception):
    """Continue implementation with new instructions, preserving work and retry budget."""


class TaskStopRequested(Exception):
    """Raised when a persisted pause/cancel/delete request is observed."""

    def __init__(self, action: str) -> None:
        super().__init__(action)
        self.action = action


TaskCancelled = TaskStopRequested


class StageBlocked(Exception):
    """Ends the task in the blocked state with a structured reason."""

    def __init__(self, reason: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}
