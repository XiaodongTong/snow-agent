"""Typed mutable state groups, host config and the runtime event hub."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from ..agent_background import BackgroundCommandManager
from ..agent_goal import GoalStateMachine
from ..agent_goal_verify import GoalRunner
from ..agent_inbox import SessionInbox
from ..agent_models import ModelEntry, ThinkingChoice
from ..agent_plan import InteractionChannel, InteractionRequest, mode_of
from ..agent_recovery import PendingRequest, Recovery
from ..agent_usage import ContextUsageSnapshot
from ..agent_worktree import WorktreeContext
from ..errors import SnowError
from .events import RuntimeEvent
from .loop.single_turn import TurnExecutionResult, merge_file_entries
from .state import ActivityPhase, RuntimeCapabilities, RuntimeSpec, SessionInfo

RuntimeObserver = Callable[[RuntimeEvent], None | Awaitable[None]]


@dataclass
class SessionBinding:
    """Objects of the currently bound root session, rebuilt together on switch."""

    on_background_event: Callable[[int, str, Any], None]
    on_interaction_request: Callable[[int, InteractionRequest], None]
    session: Any
    tools: Any
    persistence: Any
    entry: ModelEntry
    thinking: ThinkingChoice | None
    info: SessionInfo
    owns_tools: bool
    inbox: SessionInbox
    bg_unsubscribe: Callable[[], None] | None = None
    interaction_channel: InteractionChannel | None = None
    interaction_notify: Callable[[InteractionRequest], None] | None = None
    worktree_blocker: Callable[[], str | None] | None = None

    def current_info(self) -> SessionInfo:
        """Refresh metadata that can change before the first committed turn."""
        return replace(
            self.info,
            title=getattr(self.persistence, "title", self.info.title),
            persisted=getattr(self.persistence, "persisted", self.info.persisted),
            unfinished=getattr(self.persistence, "unfinished", self.info.unfinished),
        )

    @property
    def session_id(self) -> str | None:
        if self.persistence is not None:
            return getattr(self.persistence, "session_id", None)
        return self.info.session_id

    @property
    def cwd(self) -> Path:
        root = getattr(self.tools, "root", None)
        return root if isinstance(root, Path) else self.info.cwd

    @property
    def worktree(self) -> WorktreeContext | None:
        wt = getattr(self.tools, "worktree", None)
        return wt if isinstance(wt, WorktreeContext) else self.info.worktree

    @property
    def mode(self) -> str:
        return mode_of(self.tools)

    @property
    def pending_request(self) -> PendingRequest | None:
        if self.persistence is None:
            return None
        return getattr(self.persistence, "pending", None)

    @property
    def has_running_subagents(self) -> bool:
        return bool(getattr(self.session, "has_running_subagents", False))

    def background_manager(self) -> BackgroundCommandManager | None:
        mgr = getattr(self.session, "background", None)
        return mgr if mgr is not None else getattr(self.tools, "background", None)

    def has_background_work(self) -> bool:
        mgr = self.background_manager()
        return mgr is not None and bool(mgr.has_running or mgr.has_pending_deliveries)

    def has_pending_background(self) -> bool:
        mgr = self.background_manager()
        return mgr is not None and bool(mgr.has_pending_deliveries)

    def bind_worktree_blocker(self, blocker: Callable[[], str | None] | None) -> None:
        self.worktree_blocker = blocker
        setter = getattr(self.tools, "set_worktree_switch_blocker", None)
        if callable(setter):
            setter(blocker)

    def adopt(
        self,
        session: Any,
        *,
        entry: ModelEntry | None = None,
        thinking: ThinkingChoice | None = None,
        tools: Any = None,
        owns_tools: bool | None = None,
    ) -> None:
        """Swap in a new root session (and optional siblings), then rebind the inbox."""
        self.session = session
        if tools is not None:
            self.tools = tools
            if self.worktree_blocker is not None:
                self.bind_worktree_blocker(self.worktree_blocker)
        if owns_tools is not None:
            self.owns_tools = owns_tools
        if entry is not None:
            self.entry = entry
        if thinking is not None:
            self.thinking = thinking
        self.bind_session_inbox()

    def bind_session_inbox(self) -> None:
        checkpoint = (
            getattr(self.persistence, "checkpoint", None)
            if self.persistence is not None
            else None
        )
        if checkpoint is not None:
            self.session.checkpoint = checkpoint
        bind = getattr(self.session, "bind_inbox", None)
        if callable(bind):
            bind(self.inbox)

    def subscribe_background(self, generation: int) -> None:
        self.unsubscribe_background()
        mgr = self.background_manager()
        if mgr is None:
            return
        self.bg_unsubscribe = mgr.subscribe(
            lambda kind, payload: self.on_background_event(generation, kind, payload)
        )

    def unsubscribe_background(self) -> None:
        if self.bg_unsubscribe is not None:
            self.bg_unsubscribe()
            self.bg_unsubscribe = None

    def bind_interaction(self, generation: int, *, interactive: bool) -> None:
        self.unbind_interaction(cancel=False)
        if not interactive:
            return
        channel = getattr(self.tools, "interaction", None)
        if not isinstance(channel, InteractionChannel):
            return

        def _notify(req: InteractionRequest) -> None:
            self.on_interaction_request(generation, req)

        self.interaction_channel = channel
        self.interaction_notify = _notify
        channel.bind(_notify)

    def unbind_interaction(self, *, cancel: bool) -> None:
        channel = self.interaction_channel
        notify = self.interaction_notify
        self.interaction_channel = None
        self.interaction_notify = None
        if channel is None:
            return
        if cancel:
            channel.cancel()
        if notify is not None:
            channel.unbind(notify)


@dataclass
class ActivityState:
    """Run slot, event-loop binding and generation guard for one runtime."""

    loop: asyncio.AbstractEventLoop | None = None
    wake_event: asyncio.Event | None = None
    generation: int = 1
    next_run_id: int = 0
    active_run: int | None = None
    active_task: asyncio.Task[Any] | None = None
    side_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    pump_scheduled: bool = False
    phase: ActivityPhase = "idle"
    turn_started_at: float | None = None
    stopping: bool = False
    closing: bool = False
    closed: bool = False
    run_deadline: float | None = None

    @property
    def deadline_reached(self) -> bool:
        return self.run_deadline is not None and time.monotonic() >= self.run_deadline

    @property
    def turn_running(self) -> bool:
        return self.active_run is not None

    @property
    def turn_elapsed(self) -> float | None:
        if (
            self.active_run is None
            or self.phase == "switching"
            or self.turn_started_at is None
        ):
            return None
        return max(0.0, time.monotonic() - self.turn_started_at)

    def begin(self, phase: ActivityPhase, view: TurnView) -> int:
        """Acquire the run slot for ``phase`` and reset per-turn view flags."""
        self.next_run_id += 1
        run_id = self.next_run_id
        self.active_run = run_id
        self.phase = phase
        self.turn_started_at = time.monotonic()
        view.partial_answer = ""
        view.stream_kind = None
        view.last_outcome = ""
        return run_id

    def is_active(self, run_id: int, generation: int) -> bool:
        return not self.closed and generation == self.generation and self.active_run == run_id

    def release(self, run_id: int, generation: int) -> bool:
        """Reset slot ownership when this run still owns it; return whether it did."""
        if self.active_run != run_id or generation != self.generation:
            return False
        self.active_run = None
        self.active_task = None
        self.turn_started_at = None
        self.stopping = False
        return True

    def invalidate(self) -> None:
        self.generation += 1

    def wake(self) -> None:
        if self.wake_event is not None:
            self.wake_event.set()

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            if self.loop is not None and not self.loop.is_closed():
                return self.loop
            raise
        if self.loop is not running:
            self.loop = running
            self.wake_event = asyncio.Event()
        return running

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self.loop is not loop:
            self.loop = loop
            self.wake_event = asyncio.Event()

    def launch_task(self, coro: Coroutine[Any, Any, None]) -> None:
        self.active_task = self.ensure_loop().create_task(coro)


@dataclass
class InputState:
    """Session inbox and the two pause flags gating user and background input."""

    inbox: SessionInbox = field(default_factory=SessionInbox)
    inbox_paused: bool = False
    notifications_paused: bool = False


@dataclass
class TurnView:
    """Ephemeral presentation and streaming view of the current turn."""

    partial_answer: str = ""
    stream_kind: Literal["text", "thinking"] | None = None
    awaiting_steered_reply: bool = False
    last_outcome: str = ""
    model_wait: Recovery | None = None
    tools_running: dict[str, str] = field(default_factory=dict)
    usage_snapshot: ContextUsageSnapshot | None = None
    pending_interaction: InteractionRequest | None = None

    def reset(self) -> None:
        self.partial_answer = ""
        self.stream_kind = None
        self.awaiting_steered_reply = False
        self.last_outcome = ""
        self.model_wait = None
        self.tools_running.clear()
        self.usage_snapshot = None
        self.pending_interaction = None


@dataclass
class GoalState:
    """Goal machine and its runner handles for the active or paused goal."""

    machine: GoalStateMachine | None = None
    runner: GoalRunner | None = None
    last_runner: GoalRunner | None = None
    check_progress: tuple[int, int] | None = None

    @property
    def running(self) -> bool:
        return (
            self.runner is not None
            and self.machine is not None
            and self.machine.status in ("working", "verifying")
        )

    def clear(self) -> None:
        self.machine = None
        self.runner = None
        self.check_progress = None


@dataclass
class TaskAccumulator:
    """Cross-turn accumulation of one one-shot task's reply, files and errors."""

    mode: Literal["turn", "goal"] = "turn"
    files: list[dict[str, str]] = field(default_factory=list)
    reply: str = ""
    error: SnowError | None = None
    persist_error: SnowError | None = None
    wait_cancelled: bool = False
    committed: bool = False

    def reset(self, mode: Literal["turn", "goal"], goal: GoalState) -> None:
        self.mode = mode
        self.files = []
        self.reply = ""
        self.error = None
        self.persist_error = None
        self.wait_cancelled = False
        self.committed = False
        goal.last_runner = None

    def record(self, result: TurnExecutionResult) -> None:
        merge_file_entries(self.files, result.files)
        if result.outcome == "finished":
            self.reply = result.reply
            self.committed |= result.committed
            if result.persist_error is not None:
                self.persist_error = result.persist_error
        else:
            self.error = result.error

    def record_worker(self, result: TurnExecutionResult | None) -> None:
        if result is None:
            return
        merge_file_entries(self.files, result.files)
        if result.outcome == "finished":
            self.reply = result.reply
            if result.persist_error is not None:
                self.persist_error = result.persist_error


@dataclass
class ModelCatalog:
    """Mutable model catalog and default selection shared by host-level flows."""

    entries: tuple[ModelEntry, ...] = ()
    config_path: Path | None = None
    default_model_id: str | None = None


@dataclass
class RuntimeState:
    """All mutable runtime state plus immutable host configuration."""

    spec: RuntimeSpec
    capabilities: RuntimeCapabilities
    session_factory: Callable[..., Any] | None
    reviewer_session_factory: Callable[..., Any] | None
    tools_factory: Callable[[Path, Path | None, bool], Any] | None
    binding: SessionBinding
    activity: ActivityState
    inputs: InputState
    view: TurnView
    goal: GoalState
    task: TaskAccumulator
    catalog: ModelCatalog


class EventHub:
    """Observer list with synchronous and awaited event delivery."""

    def __init__(self, current_loop: Callable[[], asyncio.AbstractEventLoop | None]) -> None:
        self.observers: list[RuntimeObserver] = []
        self.current_loop = current_loop

    def subscribe(self, observer: RuntimeObserver) -> Callable[[], None]:
        self.observers.append(observer)

        def unsubscribe() -> None:
            try:
                self.observers.remove(observer)
            except ValueError:
                pass

        return unsubscribe

    def emit_sync(self, event: RuntimeEvent) -> None:
        for observer in list(self.observers):
            result = observer(event)
            if inspect.isawaitable(result):
                loop = self.current_loop()
                if loop is not None and not loop.is_closed():
                    loop.create_task(result)

    async def emit(self, event: RuntimeEvent) -> None:
        for observer in list(self.observers):
            result = observer(event)
            if inspect.isawaitable(result):
                await result


__all__ = [
    "ActivityState",
    "EventHub",
    "GoalState",
    "InputState",
    "ModelCatalog",
    "RuntimeObserver",
    "RuntimeState",
    "SessionBinding",
    "TaskAccumulator",
    "TurnView",
]
