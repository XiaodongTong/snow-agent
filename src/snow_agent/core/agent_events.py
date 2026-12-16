"""Turn events of the built-in agent loop.

:class:`~snow_agent.core.agent_loop.AgentSession` yields these frozen
dataclasses for one user turn; the TUI transcript, the Goal orchestration and
``agent run`` all consume the same events. The vocabulary lives apart from the
loop so those consumers depend on it without importing the loop, and adding an
event or a field never touches the loop's implementation. ``agent_loop``
imports and re-exports every name defined here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .agent_background import BackgroundCommandInfo, BackgroundDelivery
from .agent_inbox import InboxItem
from .agent_progress_state import STALL_REASONS, BlockedReport
from .agent_recovery import Recovery
from .agent_tools import FileChange
from .agent_usage import ContextUsageSnapshot


@dataclass(frozen=True)
class TextDelta:
    """One incremental chunk of the model's answer text."""

    text: str


@dataclass(frozen=True)
class ThinkingDelta:
    """One incremental chunk of the model's reasoning (display only).

    Re-emitted from the adapter beside the answer stream; the text is never
    folded into the reply, the history or any log output.
    """

    text: str


@dataclass(frozen=True)
class ToolCallStarted:
    """A tool call is about to execute.

    ``arguments`` carries the JSON-parsed arguments of a valid call and
    ``raw_args`` the unparsed argument fragment of an ``invalid_params``
    call; exactly one of them is set (both default to ``None`` for callers
    that construct the event with only the positional fields).
    """

    name: str
    call_id: str
    arguments: dict[str, Any] | None = None
    raw_args: str | None = None


@dataclass(frozen=True)
class ToolCallFinished:
    """One call completed. Match by call_id, as concurrent calls may finish out of order.

    ``result`` carries the (size-bounded) result envelope exactly as the
    model received it, so a UI can render call details without re-reading
    the workspace; ``duration_ms`` records wall-clock execution time;
    ``display`` carries optional display-only metadata (such as line-numbered
    Edit / Write diffs) that never joins the model history. All trailing
    fields default to ``None`` for positional compatibility.
    """

    name: str
    call_id: str
    ok: bool
    error_code: str | None = None
    result: dict[str, Any] | None = None
    duration_ms: int | None = None
    display: dict[str, Any] | None = None

    @classmethod
    def from_result(cls, call, result, duration_ms, display) -> ToolCallFinished:
        ok = bool(result.get("ok"))
        error = result.get("error")
        code = str(error.get("code")) if isinstance(error, dict) else "unknown"
        return cls(
            call.name, call.call_id, ok, None if ok else code,
            result=result, duration_ms=duration_ms, display=display,
        )


@dataclass(frozen=True)
class CompactionProgress:
    status: str
    before: int
    after: int
    reason: str = ""
    reduced_results: int = 0

    @property
    def message(self) -> str:
        suffix = f" · {self.reason}" if self.reason else ""
        count = f" · {self.reduced_results} results" if self.reduced_results else ""
        sizes = f"~{self.before:,} → ~{self.after:,} tokens{count}"
        return f"Context compaction {self.status} · {sizes}{suffix}"


@dataclass(frozen=True)
class UsageUpdated:
    """The usage / context occupancy changed after a model sub-request.

    Emitted once per sub-request right after the assistant message joined
    the history, carrying the tracker's current snapshot; display-only
    (the transcript never prints it).
    """

    snapshot: ContextUsageSnapshot


@dataclass(frozen=True)
class ModelRecoveryWait:
    """A model request is waiting for its deadline, or has just resumed."""

    recovery: Recovery | None


@dataclass(frozen=True)
class TransportRetry:
    """The turn is repeating a model request after a transport blip.

    Display only. Drop thinking and answer text that has not been printed
    yet; lines already in the terminal stay. No error is shown.
    """


@dataclass(frozen=True)
class TurnFinished:
    """The model produced the final answer for this turn.

    ``files`` lists what the turn changed (``FileChange`` entries with
    ``path`` and ``change`` of ``"created"`` / ``"modified"``), in
    first-change order; shell-side edits are not tracked. ``usage`` carries
    the session usage snapshot at turn end, or ``None`` when the running
    session predates usage tracking.
    """

    reply: str
    files: tuple[FileChange, ...]
    usage: ContextUsageSnapshot | None = None


@dataclass(frozen=True)
class SteerInjected:
    """Pending steer messages injected at a safe step boundary.

    The history is fully paired when this is emitted: a replaced model
    stream has closed, a tool batch has finished, or a tool-free response
    has completed. The steer messages are already in the neutral history.
    """

    items: tuple[InboxItem, ...]

    @property
    def texts(self) -> tuple[str, ...]:
        return tuple(item.text for item in self.items)


@dataclass(frozen=True)
class BackgroundNotificationDelivered:
    """Completed background work notifications injected at a safe step boundary."""

    notifications: tuple[BackgroundDelivery, ...]


@dataclass(frozen=True)
class TurnFailed:
    """A stall keeps paired history. Ordinary errors restore the turn snapshot.

    ``rolled_back_steers`` lists the steer messages that had already been
    injected into this turn's history and were rolled back with it; their
    text stays recoverable in the UI draft history and pending inbox items
    were never consumed. ``rolled_back_notifications`` lists background
    completions rolled back into the delivery queue for a later turn.
    """

    code: str
    message: str
    next_steps: tuple[str, ...]
    files: tuple[FileChange, ...]
    rolled_back_steers: tuple[InboxItem, ...] = ()
    usage: ContextUsageSnapshot | None = None
    rolled_back_notifications: tuple[BackgroundDelivery, ...] = ()
    recovery: Recovery | None = None
    stall_reason: str | None = None
    blocked: BlockedReport | None = None

    @classmethod
    def stalled(
        cls,
        reason: str,
        batch: int,
        files: tuple[FileChange, ...],
        usage: ContextUsageSnapshot | None = None,
        *,
        blocked: BlockedReport | None = None,
    ) -> TurnFailed:
        base = (
            f"Stopped after {batch} tool batches due to {STALL_REASONS[reason]}. "
            "Paired results retained. Task completion is unverified."
        )
        message = f"{base}\n{blocked.format_text()}" if blocked is not None else base
        return cls(
            "turn_stalled",
            message,
            ("Continue in this session with a narrower task or new evidence.",),
            files,
            usage=usage,
            stall_reason=reason,
            blocked=blocked,
        )


@dataclass(frozen=True)
class TurnCancelled:
    """The turn was cancelled; the conversation was restored to its snapshot.

    ``rolled_back_steers`` lists the steer messages injected into this turn
    and rolled back together with it (see :class:`TurnFailed`).
    ``terminated_background`` lists background commands spawned by this
    cancelled turn that were terminated with it (commands from earlier
    finished turns stay alive).
    """

    files: tuple[FileChange, ...]
    rolled_back_steers: tuple[InboxItem, ...] = ()
    usage: ContextUsageSnapshot | None = None
    rolled_back_notifications: tuple[BackgroundDelivery, ...] = ()
    terminated_background: tuple[BackgroundCommandInfo, ...] = ()


TurnEvent = (
    TextDelta
    | ThinkingDelta
    | ToolCallStarted
    | ToolCallFinished
    | SteerInjected
    | BackgroundNotificationDelivered
    | CompactionProgress
    | UsageUpdated
    | ModelRecoveryWait
    | TransportRetry
    | TurnFinished
    | TurnFailed
    | TurnCancelled
)
