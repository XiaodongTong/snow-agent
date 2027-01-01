"""Value objects, capabilities and read-only snapshots for :mod:`agent_runtime`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..agent_background import BackgroundCommandInfo, SubagentInfo
from ..agent_goal import GoalSnapshot
from ..agent_inbox import InboxItem
from ..agent_models import ModelEntry, ModelsConfig, ThinkingChoice
from ..agent_plan import AUTO, InteractionRequest
from ..agent_recovery import PendingRequest, Recovery
from ..agent_session_store import ReplayTurn, SessionStore
from ..agent_unfinished import UnfinishedTurn
from ..agent_usage import ContextUsageSnapshot
from ..agent_worktree import WorktreeContext
from ..errors import SnowError

ActivityPhase = Literal[
    "idle",
    "turn",
    "background_turn",
    "goal_working",
    "goal_verifying",
    "compacting",
    "switching",
    "closing",
    "closed",
]

TurnSource = Literal["user", "resume", "background", "goal"]


@dataclass(frozen=True)
class RuntimeCapabilities:
    """Explicit behavioral capabilities declared by the host at assembly time."""

    interactive: bool
    chat_rules: bool
    plan_mode: bool
    allow_goal_resume: bool
    remember_model_default: bool


INTERACTIVE_CAPABILITIES = RuntimeCapabilities(
    interactive=True,
    chat_rules=True,
    plan_mode=True,
    allow_goal_resume=True,
    remember_model_default=True,
)

ONESHOT_CAPABILITIES = RuntimeCapabilities(
    interactive=False,
    chat_rules=False,
    plan_mode=False,
    allow_goal_resume=False,
    remember_model_default=False,
)


@dataclass(frozen=True)
class RuntimeSpec:
    """Everything needed to open one root :class:`AgentRuntime` session."""

    capabilities: RuntimeCapabilities = ONESHOT_CAPABILITIES
    config: ModelsConfig | None = None
    config_path: str | Path | None = None
    entries: tuple[ModelEntry, ...] = ()
    entry: ModelEntry | None = None
    default_model_id: str | None = None
    model_id: str | None = None
    reasoning: str | None = None
    thinking: ThinkingChoice | None = None
    cwd: str | Path | None = None
    worktree: WorktreeContext | None = None
    session_id: str | None = None
    continue_latest: bool = False
    store: SessionStore | None = None
    tools: Any = None
    tools_factory: Callable[[Path, Path | None, bool], Any] | None = None
    persistence: Any = None
    use_persistence: bool = True
    session_factory: Callable[..., Any] | None = None
    reviewer_session_factory: Callable[[Any, Any], Any] | None = None
    initial_history: tuple[Any, ...] = ()
    initial_turns: tuple[ReplayTurn, ...] = ()
    total_turns: int = 0
    startup_notes: tuple[str, ...] = ()
    run_deadline: float | None = None  # Absolute time.monotonic() for an ordinary run.


@dataclass(frozen=True)
class SessionInfo:
    """Immutable metadata and replayable history of an opened or switched session."""

    session_id: str | None
    cwd: Path
    entry: ModelEntry
    thinking: ThinkingChoice | None
    persisted: bool
    resumed: bool
    turn_count: int
    turns: tuple[ReplayTurn, ...] = ()
    total_turns: int = 0
    model_fallback_from: str | None = None
    notes: tuple[str, ...] = ()
    orphaned_background: tuple[tuple[str, str], ...] = ()
    worktree: WorktreeContext | None = None
    title: str = ""
    unfinished: UnfinishedTurn | None = None


@dataclass(frozen=True)
class SubmitResult:
    """Result of submitting one user input to the runtime."""

    accepted: bool
    kind: Literal["inbox", "goal_steering", "rejected"]
    item: InboxItem | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ModelSwitchResult:
    """Outcome of switching the active session's model or thinking intensity."""

    changed: bool
    entry: ModelEntry
    thinking: ThinkingChoice | None
    default_saved: bool = False
    default_error: SnowError | None = None
    sync_error: SnowError | None = None


@dataclass(frozen=True)
class RuntimeSnapshot:
    """Read-only point-in-time view of one :class:`AgentRuntime` instance."""

    session_id: str | None
    cwd: Path
    entry: ModelEntry
    thinking: ThinkingChoice | None
    mode: str = AUTO
    phase: ActivityPhase = "idle"
    turn_running: bool = False
    stopping: bool = False
    streaming_text: bool = False
    streaming_thinking: bool = False
    awaiting_steered_reply: bool = False
    last_outcome: str = ""
    inbox_paused: bool = False
    notifications_paused: bool = False
    pending_items: tuple[InboxItem, ...] = ()
    pending_steers: tuple[InboxItem, ...] = ()
    pending_queues: tuple[InboxItem, ...] = ()
    running_tools: tuple[tuple[str, str], ...] = ()
    current_tool: str | None = None
    background_running_count: int = 0
    background_commands: tuple[BackgroundCommandInfo, ...] = ()
    has_running_subagents: bool = False
    running_subagents: tuple[SubagentInfo, ...] = ()
    waiting_for_subagents: bool = False
    model_wait: Recovery | None = None
    pending_request: PendingRequest | None = None
    request_paused: bool = False
    interaction: InteractionRequest | None = None
    goal: GoalSnapshot | None = None
    goal_running: bool = False
    goal_active_elapsed: float | None = None
    goal_check_progress: tuple[int, int] | None = None
    usage: ContextUsageSnapshot | None = None
    persisted: bool = False
    turn_count: int = 0
    orphaned_background: tuple[tuple[str, str], ...] = ()
    worktree: WorktreeContext | None = None


@dataclass(frozen=True)
class RuntimeOutcome:
    """Terminal result returned by :meth:`AgentRuntime.wait_for_completion`."""

    ok: bool
    session_id: str | None
    entry: ModelEntry
    reply: str = ""
    files: tuple[dict[str, str], ...] = ()
    usage: ContextUsageSnapshot | None = None
    goal: GoalSnapshot | None = None
    model_fallback_from: str | None = None
    error: SnowError | None = None
    persist_error: SnowError | None = None
    executed: bool = True
    notes: tuple[str, ...] = field(default=())
    deadline_reached: bool = False
    files_incomplete: bool = False


__all__ = [
    "ActivityPhase",
    "INTERACTIVE_CAPABILITIES",
    "ModelSwitchResult",
    "ONESHOT_CAPABILITIES",
    "RuntimeCapabilities",
    "RuntimeOutcome",
    "RuntimeSnapshot",
    "RuntimeSpec",
    "SessionInfo",
    "SubmitResult",
    "TurnSource",
]
