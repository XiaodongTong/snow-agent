"""Structured runtime events observed by CLI, TUI and future hosts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..agent_background import BackgroundDelivery
from ..agent_events import TurnEvent
from ..agent_goal import GoalEvent
from ..agent_models import ModelEntry, ThinkingChoice
from ..agent_plan import InteractionRequest
from ..agent_worktree import WorktreeContext
from ..errors import SnowError
from .state import RuntimeOutcome, RuntimeSnapshot, SessionInfo, TurnSource


@dataclass(frozen=True)
class TurnStarted:
    """A root-session turn (user, resumed, background delivery or goal worker) began."""

    session_id: str | None
    run_id: int
    user_text: str
    source: TurnSource
    background_delivery: BackgroundDelivery | None = None


@dataclass(frozen=True)
class TurnEventObserved:
    """One turn event yielded by the active session, after runtime state updated."""

    session_id: str | None
    run_id: int
    event: TurnEvent
    model_id: str
    task_settled: bool = True


@dataclass(frozen=True)
class SteersSettled:
    """The first non-empty response after a steer arrived; pending steer indicator ends."""

    session_id: str | None
    run_id: int


@dataclass(frozen=True)
class TurnCommitted:
    """One finished turn was persisted to the session store (single commit point)."""

    session_id: str | None
    run_id: int
    turn_no: int | None
    user_text: str
    reply: str
    files: tuple[dict[str, str], ...]
    recovered: bool
    source: TurnSource
    save_transcript: Callable[[str], None] | None = None


@dataclass(frozen=True)
class TurnPersistenceFailed:
    """A finished turn could not be persisted (execution already ended; never re-run)."""

    session_id: str | None
    run_id: int
    code: str
    message: str
    next_steps: tuple[str, ...] = ()
    error: SnowError | None = None


@dataclass(frozen=True)
class TurnEnded:
    """A single turn finished, failed or was cancelled (after commit or rollback).

    ``reply`` is the final text of a finished turn (empty otherwise); hosts use
    it to announce the outcome without replaying the turn events.
    """

    session_id: str | None
    run_id: int
    outcome: Literal["finished", "failed", "cancelled"]
    source: TurnSource
    error: SnowError | None = None
    reply: str = ""
    task_settled: bool = True


@dataclass(frozen=True)
class BackgroundCompleted:
    """A background Bash command or subagent completed while idle or ready to display."""

    session_id: str | None
    delivery: BackgroundDelivery


@dataclass(frozen=True)
class GoalEventObserved:
    """One event emitted by the runtime's Goal orchestration."""

    session_id: str | None
    run_id: int
    event: GoalEvent


@dataclass(frozen=True)
class InteractionRequested:
    """A Plan-mode interactive tool (AskUserQuestion / SubmitPlan) awaits host input."""

    session_id: str | None
    request: InteractionRequest


@dataclass(frozen=True)
class InteractionResolved:
    """An interactive request received a validated host answer."""

    session_id: str | None
    request_id: int
    tool: str
    answer: dict[str, Any]
    switched_to_auto: bool = False


@dataclass(frozen=True)
class ModeChanged:
    """Session mode changed between Auto and Plan."""

    session_id: str | None
    mode: str
    during_turn: bool = False


@dataclass(frozen=True)
class ModelChanged:
    """Active model entry or thinking intensity changed."""

    session_id: str | None
    entry: ModelEntry
    thinking: ThinkingChoice | None


@dataclass(frozen=True)
class SessionSwitched:
    """The runtime switched to a new, resumed or different-workspace session."""

    session_id: str | None
    info: SessionInfo
    previous_session_id: str | None
    previous_persisted: bool
    kind: Literal["new", "resume", "project"]


@dataclass(frozen=True)
class WorktreeChanged:
    """The active session entered or exited an isolated git worktree in-place."""

    session_id: str | None
    cwd: Path
    worktree: WorktreeContext | None
    previous_cwd: Path
    action: Literal["entered", "exited"]


@dataclass(frozen=True)
class RuntimeNote:
    """Non-secret diagnostic or status notice for hosts to display if desired."""

    session_id: str | None
    message: str
    level: Literal["note", "error"] = "note"
    error: SnowError | None = None


@dataclass(frozen=True)
class StateChanged:
    """The runtime's observable snapshot changed."""

    snapshot: RuntimeSnapshot


@dataclass(frozen=True)
class TaskCompleted:
    """A one-shot task (including background continuations or a goal) converged."""

    outcome: RuntimeOutcome


RuntimeEvent = (
    TurnStarted
    | TurnEventObserved
    | SteersSettled
    | TurnCommitted
    | TurnPersistenceFailed
    | TurnEnded
    | BackgroundCompleted
    | GoalEventObserved
    | InteractionRequested
    | InteractionResolved
    | ModeChanged
    | ModelChanged
    | SessionSwitched
    | WorktreeChanged
    | RuntimeNote
    | StateChanged
    | TaskCompleted
)

__all__ = [
    "BackgroundCompleted",
    "GoalEventObserved",
    "InteractionRequested",
    "InteractionResolved",
    "ModeChanged",
    "ModelChanged",
    "RuntimeEvent",
    "RuntimeNote",
    "SessionSwitched",
    "StateChanged",
    "SteersSettled",
    "TaskCompleted",
    "TurnCommitted",
    "TurnEnded",
    "TurnEventObserved",
    "TurnPersistenceFailed",
    "TurnStarted",
    "WorktreeChanged",
]
