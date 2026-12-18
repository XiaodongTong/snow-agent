"""In-process ``AgentRuntime`` owning one root built-in agent session lifecycle."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, Literal

from ..agent_background import (
    BackgroundCommandInfo,
    BackgroundCommandManager,
    BackgroundDelivery,
    BackgroundNotification,
    SubagentNotification,
)
from ..agent_goal import (
    STOP_USER_INTERRUPTED,
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
)
from ..agent_goal_verify import GoalRunner
from ..agent_inbox import Delivery, InboxItem, SessionInbox
from ..agent_models import ModelEntry, ModelsConfig, ThinkingChoice
from ..agent_plan import (
    AUTO,
    PLAN,
    QUESTION_TOOL,
    InteractionChannel,
    InteractionRequest,
    mode_of,
)
from ..agent_recovery import PendingRequest, Recovery
from ..agent_usage import ContextUsageSnapshot
from ..errors import SnowError
from ..logutil import log_event
from .assembly import (
    AssembledSession,
    build_root_session,
    open_runtime_session,
)
from .completion import evaluate_completion
from .events import (
    BackgroundCompleted,
    InteractionRequested,
    InteractionResolved,
    ModeChanged,
    RuntimeEvent,
    RuntimeNote,
    StateChanged,
    TaskCompleted,
)
from .goal_driver import (
    clear_goal as _clear_goal,
)
from .goal_driver import (
    enqueue_goal_steering as _enqueue_goal_steering,
)
from .goal_driver import (
    pause_goal as _pause_goal,
)
from .goal_driver import (
    recall_goal_steering as _recall_goal_steering,
)
from .goal_driver import (
    resume_goal as _resume_goal,
)
from .goal_driver import (
    start_goal as _start_goal,
)
from .scheduler import (
    apply_turn_event_state,
    finish_run,
    launch_turn,
    on_persist_failed,
    on_turn_committed,
    pump_next,
    run_compaction,
)
from .state import (
    ActivityPhase,
    ModelSwitchResult,
    RuntimeCapabilities,
    RuntimeOutcome,
    RuntimeSnapshot,
    RuntimeSpec,
    SessionInfo,
    SubmitResult,
)
from .switching import (
    request_switch_to_new as _request_switch_to_new,
)
from .switching import (
    request_switch_to_resumed as _request_switch_to_resumed,
)
from .switching import (
    switch_model as _switch_model,
)
from .switching import (
    switch_to_new as _switch_to_new,
)
from .switching import (
    switch_to_resumed as _switch_to_resumed,
)
from .turn_runner import TurnInput

RuntimeObserver = Callable[[RuntimeEvent], None | Awaitable[None]]


class AgentRuntime:
    """Single lifecycle and scheduling owner for one built-in agent root session."""

    def __init__(self, spec: RuntimeSpec, *, assembled: AssembledSession | None = None) -> None:
        self._spec = spec
        self.capabilities: RuntimeCapabilities = spec.capabilities
        loaded = assembled if assembled is not None else open_runtime_session(spec)
        self._entry: ModelEntry = loaded.entry
        self._thinking: ThinkingChoice | None = loaded.thinking
        self._tools: Any = loaded.tools
        self._session: Any = loaded.session
        self._persistence: Any = loaded.persistence
        self._info: SessionInfo = loaded.info
        self._entries: tuple[ModelEntry, ...] = loaded.entries
        self._config_path: Path | None = loaded.config_path
        self._default_model_id: str | None = loaded.default_model_id
        self._owns_tools: bool = loaded.owns_tools
        self._owns_persistence: bool = loaded.owns_persistence
        self._session_factory = spec.session_factory or build_root_session
        self._reviewer_session_factory = spec.reviewer_session_factory
        self._tools_factory = spec.tools_factory

        self._inbox = SessionInbox()
        self._bind_session_inbox()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._observers: list[RuntimeObserver] = []

        self._generation = 1
        self._next_run_id = 0
        self._active_run: int | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._pump_scheduled = False

        self._phase: ActivityPhase = "idle"
        self._stopping = False
        self._closing = False
        self._closed = False
        self._inbox_paused = False
        self._notifications_paused = False
        self._streaming_text = False
        self._awaiting_steered_reply = False
        self._last_outcome = ""
        self._model_wait: Recovery | None = None
        self._tools_running: dict[str, str] = {}
        self._usage_snapshot: ContextUsageSnapshot | None = None
        self._pending_interaction: InteractionRequest | None = None

        self._goal: GoalStateMachine | None = None
        self._goal_runner: GoalRunner | None = None
        self._last_goal_runner: GoalRunner | None = None
        self._goal_check_progress: tuple[int, int] | None = None

        self._task_mode: Literal["turn", "goal"] = "turn"
        self._task_files: list[dict[str, str]] = []
        self._task_reply: str = ""
        self._task_error: SnowError | None = None
        self._task_persist_error: SnowError | None = None
        self._task_wait_cancelled = False

        self._bg_unsubscribe: Callable[[], None] | None = None
        self._interaction_channel: InteractionChannel | None = None
        self._interaction_notify: Callable[[InteractionRequest], None] | None = None
        self._subscribe_background()
        self._bind_interaction()

    @classmethod
    def open(cls, spec: RuntimeSpec) -> AgentRuntime:
        return cls(spec)

    # ---- read-only metadata & snapshots --------------------------------------------

    @property
    def info(self) -> SessionInfo:
        return self._info

    @property
    def session_id(self) -> str | None:
        if self._persistence is not None:
            return getattr(self._persistence, "session_id", None)
        return self._info.session_id

    @property
    def cwd(self) -> Path:
        root = getattr(self._tools, "root", None)
        return root if isinstance(root, Path) else self._info.cwd

    @property
    def entry(self) -> ModelEntry:
        return self._entry

    @property
    def entries(self) -> tuple[ModelEntry, ...]:
        return self._entries

    @property
    def thinking(self) -> ThinkingChoice | None:
        return self._thinking

    @property
    def config_path(self) -> Path | None:
        return self._config_path

    @property
    def default_model_id(self) -> str | None:
        return self._default_model_id

    @property
    def mode(self) -> str:
        return mode_of(self._tools)

    @property
    def turn_running(self) -> bool:
        return self._active_run is not None

    @property
    def goal_running(self) -> bool:
        return (
            self._goal_runner is not None
            and self._goal is not None
            and self._goal.status in ("working", "verifying")
        )

    @property
    def pending_request(self) -> PendingRequest | None:
        if self._persistence is None:
            return None
        return getattr(self._persistence, "pending", None)

    @property
    def request_paused(self) -> bool:
        return self.pending_request is not None and not self.turn_running

    @property
    def has_running_subagents(self) -> bool:
        return bool(getattr(self._session, "has_running_subagents", False))

    @property
    def has_background_support(self) -> bool:
        return self._background_manager() is not None

    @property
    def closed(self) -> bool:
        return self._closed

    def snapshot(self) -> RuntimeSnapshot:
        """Return a read-only point-in-time snapshot of all runtime state."""
        mgr = self._background_manager()
        running_bg = mgr.running_commands(include_output=False) if mgr is not None else ()
        goal_snap = self._goal.snapshot() if self._goal is not None else None
        goal_elapsed = (
            self._goal.active_elapsed() if self.goal_running and self._goal is not None else None
        )
        persisted = (
            bool(getattr(self._persistence, "persisted", False))
            if self._persistence is not None
            else False
        )
        turn_count = (
            int(getattr(self._persistence, "turn_count", 0))
            if self._persistence is not None
            else 0
        )
        return RuntimeSnapshot(
            session_id=self.session_id,
            cwd=self.cwd,
            entry=self._entry,
            thinking=self._thinking,
            mode=self.mode,
            phase=self._phase,
            turn_running=self.turn_running,
            stopping=self._stopping,
            streaming_text=self._streaming_text,
            awaiting_steered_reply=self._awaiting_steered_reply,
            last_outcome=self._last_outcome,
            inbox_paused=self._inbox_paused,
            notifications_paused=self._notifications_paused,
            pending_items=self._inbox.pending_items,
            pending_steers=self._inbox.pending_steers,
            pending_queues=self._inbox.pending_queues,
            running_tools=tuple(self._tools_running.items()),
            current_tool=", ".join(self._tools_running.values()) or None,
            background_running_count=len(running_bg),
            background_commands=running_bg,
            has_running_subagents=self.has_running_subagents,
            model_wait=self._model_wait,
            pending_request=self.pending_request,
            request_paused=self.request_paused,
            interaction=self._pending_interaction,
            goal=goal_snap,
            goal_running=self.goal_running,
            goal_active_elapsed=goal_elapsed,
            goal_check_progress=self._goal_check_progress,
            usage=self._usage_snapshot,
            persisted=persisted,
            turn_count=turn_count,
            orphaned_background=tuple(getattr(self._session, "orphaned_background", ()) or ()),
        )

    # ---- observation & event loop binding ------------------------------------------

    def attach_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if self._loop is not loop:
            self._loop = loop
            self._wake_event = asyncio.Event()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            raise
        if self._loop is not running:
            self._loop = running
            self._wake_event = asyncio.Event()
        return running

    def _wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def subscribe(self, observer: RuntimeObserver) -> Callable[[], None]:
        self._observers.append(observer)

        def unsubscribe() -> None:
            try:
                self._observers.remove(observer)
            except ValueError:
                pass

        return unsubscribe

    def _emit_sync(self, event: RuntimeEvent) -> None:
        for observer in list(self._observers):
            result = observer(event)
            if inspect.isawaitable(result):
                loop = self._loop
                if loop is not None and not loop.is_closed():
                    loop.create_task(result)

    async def _emit(self, event: RuntimeEvent) -> None:
        for observer in list(self._observers):
            result = observer(event)
            if inspect.isawaitable(result):
                await result

    def _emit_state(self) -> None:
        self._emit_sync(StateChanged(self.snapshot()))
        self._wake()

    # ---- skills & user input -------------------------------------------------------

    def list_skills(self) -> Any:
        lister = getattr(self._tools, "list_skills", None)
        return lister() if callable(lister) else None

    def try_submit_skill(self, text: str) -> SubmitResult:
        resolver = getattr(self._tools, "resolve_skill", None)
        if not callable(resolver):
            return SubmitResult(accepted=False, kind="rejected", reason="skills_unavailable")
        invocation = resolver(text)
        if invocation is None:
            return SubmitResult(accepted=False, kind="rejected", reason="not_a_skill")
        return self.submit(text, delivery="queue", task_text=invocation.text, resolve_skill=False)

    def submit(
        self,
        text: str,
        *,
        delivery: Delivery = "queue",
        resume_if_paused: bool = True,
        task_text: str | None = None,
        resolve_skill: bool = True,
    ) -> SubmitResult:
        if self._closed or self._closing or self._phase == "switching":
            return SubmitResult(accepted=False, kind="rejected", reason="runtime_unavailable")
        if not isinstance(text, str) or not text.strip():
            raise SnowError(
                "invalid_task_input",
                "The task text is empty.",
                next_steps=("Pass a non-empty message or task.",),
            )
        if not self.capabilities.interactive and self.pending_request is not None:
            self._persistence.require_no_pending()

        effective_task_text = task_text
        if effective_task_text is None and resolve_skill:
            resolver = getattr(self._tools, "resolve_skill", None)
            if callable(resolver):
                invocation = resolver(text)
                if invocation is not None:
                    effective_task_text = invocation.text

        goal = self._goal
        if goal is not None and self.goal_running:
            goal.add_steering((effective_task_text or text,))
            log_event("agent_goal_steering_enqueued", pending=len(goal.pending_steering))
            self._emit_state()
            return SubmitResult(accepted=True, kind="goal_steering")
        if goal is not None and goal.status == "paused":
            goal.intervened_while_paused = True

        item = self._inbox.enqueue(text, delivery, task_text=effective_task_text)
        log_event(
            "agent_inbox_enqueued",
            delivery=item.delivery,
            pending_steers=len(self._inbox.pending_steers),
            pending_queues=len(self._inbox.pending_queues),
        )
        if not self.turn_running and resume_if_paused:
            self._inbox_paused = False
            self._notifications_paused = False
        if not self.turn_running and not self.capabilities.interactive:
            self._reset_oneshot_accumulator("turn")
        pump_next(self)
        return SubmitResult(accepted=True, kind="inbox", item=item)

    def promote(self, *, latest: bool = False) -> InboxItem | None:
        if self._closed or self._closing:
            return None
        if latest:
            queued = self._inbox.pending_queues
            item = self._inbox.promote_to_steer(queued[-1].id) if queued else None
        else:
            item = self._inbox.promote_oldest_queue()
        if item is not None:
            if self.request_paused:
                self._inbox_paused = False
                self._notifications_paused = False
            log_event(
                "agent_inbox_promoted",
                pending_steers=len(self._inbox.pending_steers),
                pending_queues=len(self._inbox.pending_queues),
            )
            pump_next(self)
        return item

    def recall(self) -> InboxItem | None:
        item = self._inbox.recall_latest()
        if item is not None:
            if not self._inbox and not self.turn_running:
                self._inbox_paused = False
            log_event(
                "agent_inbox_recalled",
                pending_steers=len(self._inbox.pending_steers),
                pending_queues=len(self._inbox.pending_queues),
            )
            self._emit_state()
        return item

    def recall_text(self) -> str | None:
        steering = self.recall_goal_steering()
        if steering is not None:
            return steering
        item = self.recall()
        return item.text if item is not None else None

    def resume_inbox(self) -> None:
        if self._closed or self._closing or self.turn_running:
            return
        has_bg = self._has_pending_background()
        if (self._inbox_paused and self._inbox) or (self._notifications_paused and has_bg):
            self._inbox_paused = False
            self._notifications_paused = False
            pump_next(self)

    def clear_outcome(self) -> None:
        self._last_outcome = ""

    # ---- stop, recovery & compaction -----------------------------------------------

    def stop(self) -> None:
        if self._closed:
            return
        if self.goal_running:
            if self._stopping:
                return
            self._stopping = True
            assert self._goal_runner is not None
            self._goal_runner.request_pause(STOP_USER_INTERRUPTED)
            self._emit_state()
            return
        if (
            not self.capabilities.interactive
            and not self.turn_running
            and self._has_background_work()
        ):
            self._task_wait_cancelled = True
            self._inbox_paused = True
            self._notifications_paused = True
            cancel = getattr(self._session, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._emit_state()
            return
        if self._stopping or not (self.turn_running or self.has_running_subagents):
            return
        self._stopping = self.turn_running
        self._inbox_paused = True
        if self.has_running_subagents:
            self._notifications_paused = True
        cancel = getattr(self._session, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        self._emit_state()

    def retry_request(self, *, automatic: bool = False) -> None:
        if self._closed or self._closing:
            return
        pending = self.pending_request
        if pending is None or self.turn_running:
            if automatic:
                return
            raise SnowError(
                "model_recovery_not_found",
                "The session has no pending model request.",
                next_steps=("Pass --task TEXT to start a new turn.",),
                details={"session_id": self.session_id} if self.session_id else {},
            )
        if automatic and not pending.recovery.waiting:
            self._emit_state()
            return
        if pending.owner == "goal" and self._goal is not None:
            self.resume_goal()
            return
        if not self.capabilities.interactive:
            self._reset_oneshot_accumulator("turn")
        self._inbox_paused = False
        self._notifications_paused = False
        launch_turn(
            self,
            TurnInput(
                user_text=pending.user_text,
                model_text=None,
                resume=True,
                owner="turn",
                source="resume",
            ),
        )

    def cancel_request(self) -> None:
        if self.pending_request is None:
            raise SnowError("model_recovery_not_found", "No pending model request to cancel.")
        if self.turn_running:
            self.stop()
            return
        self._persistence.save_pending(None)
        self._inbox_paused = True
        self._last_outcome = "cancelled"
        self._emit_state()

    def start_compaction(self) -> None:
        if self._closed or self._closing or self._phase == "switching":
            raise SnowError("invalid_arguments", "Cannot compact while closing or switching.")
        if self.goal_running:
            raise SnowError("turn_in_progress", "Pause the running goal before using /compact.")
        if self.turn_running:
            raise SnowError(
                "turn_in_progress", "Wait for the active turn to finish before /compact."
            )
        if self.pending_request is not None:
            raise SnowError(
                "model_recovery_pending", "Pending model request. Use /retry or /retry cancel."
            )
        run_id = self._begin_run("compacting")
        self._launch_task(run_compaction(self, run_id, self._generation))

    # ---- mode, interaction & model control -----------------------------------------

    def set_mode(self, mode: str, *, during_turn: bool = False) -> None:
        if mode == PLAN and not self.capabilities.plan_mode:
            raise SnowError(
                "invalid_arguments",
                "Plan mode is only available in interactive chat sessions.",
            )
        if not during_turn and (self.turn_running or self.has_running_subagents):
            raise SnowError("turn_in_progress", "Finish or stop the turn before switching modes.")
        switch = getattr(self._session, "set_mode", None)
        if callable(switch):
            switch(mode, during_turn=during_turn)
        else:
            self._set_tools_mode(mode)
        self._emit_sync(ModeChanged(self.session_id, self.mode, during_turn=during_turn))
        self._emit_state()

    def respond_interaction(self, request_id: int, result: dict[str, Any] | None) -> bool:
        if self._closed or self._closing or self._interaction_channel is None:
            return False
        channel = self._interaction_channel
        pending = channel.pending
        if pending is None or pending.id != request_id:
            return False

        raw = result if isinstance(result, dict) else {}
        switched_to_auto = False
        if pending.tool == QUESTION_TOOL:
            normalized: dict[str, Any] = {"answers": list(raw.get("answers") or [])}
        else:
            decision = raw.get("decision", "revise")
            if decision == "execute":
                normalized = {"decision": "execute"}
                self.set_mode(AUTO, during_turn=True)
                switched_to_auto = True
            elif decision == "save":
                path = raw.get("path")
                if isinstance(path, str) and path.strip():
                    normalized = {"decision": "save", "path": path.strip()}
                    self.set_mode(AUTO, during_turn=True)
                    switched_to_auto = True
                else:
                    normalized = {"decision": "revise"}
            else:
                feedback = raw.get("feedback")
                normalized = {"decision": "revise"}
                if isinstance(feedback, str) and feedback:
                    normalized["feedback"] = feedback

        self._pending_interaction = None
        accepted = channel.respond(request_id, normalized)
        if accepted:
            self._emit_sync(
                InteractionResolved(
                    self.session_id,
                    request_id,
                    pending.tool,
                    normalized,
                    switched_to_auto=switched_to_auto,
                )
            )
        self._emit_state()
        return accepted

    def switch_model(
        self,
        entry: ModelEntry,
        thinking: ThinkingChoice | None = None,
        *,
        remember_default: bool | None = None,
        entries: tuple[ModelEntry, ...] | None = None,
    ) -> ModelSwitchResult:
        return _switch_model(
            self, entry, thinking, remember_default=remember_default, entries=entries
        )

    def update_entries(self, entries: tuple[ModelEntry, ...]) -> None:
        self._entries = tuple(entries)

    # ---- goal control --------------------------------------------------------------

    def start_goal(self, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        _start_goal(self, objective, criteria, budget)

    def pause_goal(self) -> None:
        _pause_goal(self)

    def resume_goal(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
        steering: tuple[str, ...] = (),
    ) -> None:
        _resume_goal(
            self,
            max_rounds=max_rounds,
            max_stalls=max_stalls,
            max_duration_seconds=max_duration_seconds,
            steering=steering,
        )

    def clear_goal(self) -> None:
        _clear_goal(self)

    def enqueue_goal_steering(self, text: str) -> None:
        _enqueue_goal_steering(self, text)

    def recall_goal_steering(self) -> str | None:
        return _recall_goal_steering(self)

    # ---- background inspection & control -------------------------------------------

    def background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self._background_manager()
        return mgr.all_commands(include_output=include_output) if mgr is not None else ()

    def running_background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self._background_manager()
        return mgr.running_commands(include_output=include_output) if mgr is not None else ()

    def get_background_command(
        self, command_id: str, *, include_output: bool = True
    ) -> BackgroundCommandInfo | None:
        mgr = self._background_manager()
        return mgr.get_command(command_id, include_output=include_output) if mgr else None

    def stop_background_command(
        self, command_id: str, *, by_user: bool = True
    ) -> BackgroundCommandInfo | None:
        mgr = self._background_manager()
        if mgr is None:
            return None
        info = mgr.stop_command(command_id, by_user=by_user)
        self._emit_state()
        return info

    def stop_all_background_commands(self, *, by_user: bool = True) -> int:
        mgr = self._background_manager()
        if mgr is None:
            return 0
        running = mgr.running_commands(include_output=False)
        for item in running:
            mgr.stop_command(item.command_id, by_user=by_user)
        if running:
            self._emit_state()
        return len(running)

    # ---- session switching & closing -----------------------------------------------

    def check_switch_allowed(self, action: str = "switch sessions") -> None:
        if self._closed or self._closing or self._phase == "switching":
            raise SnowError(
                "session_switch_blocked",
                f"Cannot {action} while the runtime is switching or closing.",
            )
        if self.turn_running or self._inbox.has_pending:
            raise SnowError(
                "session_switch_blocked",
                f"Stop the turn (ctrl+c) and recall pending messages (↑) before you {action}.",
            )

    async def switch_to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
    ) -> SessionInfo:
        return await _switch_to_new(self, workspace=workspace, tools=tools, kind=kind)

    def request_switch_to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        return _request_switch_to_new(
            self, workspace=workspace, tools=tools, kind=kind, on_done=on_done
        )

    async def switch_to_resumed(
        self, target_session_id: str, *, config: ModelsConfig | None = None
    ) -> SessionInfo:
        return await _switch_to_resumed(self, target_session_id, config=config)

    def request_switch_to_resumed(
        self,
        target_session_id: str,
        *,
        config: ModelsConfig | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        return _request_switch_to_resumed(
            self, target_session_id, config=config, on_done=on_done
        )

    def save_turn_transcript(
        self,
        session_id: str,
        turn_no: int,
        rendered: str,
        *,
        generation: int | None = None,
    ) -> bool:
        if self._closed or self._persistence is None:
            return False
        if generation is not None and generation != self._generation:
            return False
        if session_id != self.session_id:
            return False
        store = getattr(self._persistence, "store", None)
        if store is None:
            return False
        try:
            store.update_turn_transcript(session_id, turn_no, rendered)
        except (OSError, SnowError, sqlite3.Error) as err:
            self._emit_sync(
                RuntimeNote(
                    session_id,
                    "session persist failed: chat view could not be saved.",
                    level="error",
                    error=err if isinstance(err, SnowError) else None,
                )
            )
            return False
        return True

    async def close(self) -> None:
        if self._closed:
            return
        self._closing = True
        self._phase = "closing"
        self._generation += 1
        self._unsubscribe_background()
        self._unbind_interaction(cancel=True)

        active_task = self._active_task
        if self.turn_running:
            if self.pending_request is not None and self._persistence is not None:
                self._persistence.preserve_pending_on_cancel = True
            self.stop()
        if active_task is not None and not active_task.done():
            try:
                await active_task
            except BaseException:
                pass
        self._active_run = None
        self._active_task = None
        self._clear_goal_internal()

        await self._close_subagents()
        self._terminate_all_background(reset=False)
        if self._owns_tools and self._tools is not None:
            close_tools = getattr(self._tools, "close", None)
            if callable(close_tools):
                close_tools()
        if self._persistence is not None:
            close_persist = getattr(self._persistence, "close", None)
            if callable(close_persist):
                close_persist()

        self._closed = True
        self._phase = "closed"
        self._wake()

    def close_sync(self) -> None:
        if self._closed:
            return
        self._closing = True
        self._phase = "closing"
        self._generation += 1
        self._unsubscribe_background()
        self._unbind_interaction(cancel=True)
        self._terminate_all_background(reset=False)
        if self._owns_tools and self._tools is not None:
            close_tools = getattr(self._tools, "close", None)
            if callable(close_tools):
                close_tools()
        if self._persistence is not None:
            close_persist = getattr(self._persistence, "close", None)
            if callable(close_persist):
                close_persist()
        self._closed = True
        self._phase = "closed"

    # ---- one-shot completion waiting -----------------------------------------------

    async def wait_for_completion(self) -> RuntimeOutcome:
        self._ensure_loop()
        assert self._wake_event is not None
        while True:
            if self._active_run is None and not self._pump_scheduled:
                pump_next(self)
            outcome = evaluate_completion(self)
            if outcome is not None:
                await self._emit(TaskCompleted(outcome))
                return outcome
            if self._closed:
                return RuntimeOutcome(
                    ok=False,
                    session_id=self.session_id,
                    entry=self._entry,
                    reply=self._task_reply,
                    files=tuple(self._task_files),
                    usage=self._current_usage(),
                    model_fallback_from=self._info.model_fallback_from,
                )
            self._wake_event.clear()
            await self._wake_event.wait()

    # ---- internal helpers shared with scheduler / goal_driver / switching ----------

    def _reset_oneshot_accumulator(self, mode: Literal["turn", "goal"]) -> None:
        self._task_mode = mode
        self._task_files = []
        self._task_reply = ""
        self._task_error = None
        self._task_persist_error = None
        self._task_wait_cancelled = False
        self._last_goal_runner = None

    def _begin_run(self, phase: ActivityPhase, *, emit_state: bool = True) -> int:
        self._next_run_id += 1
        run_id = self._next_run_id
        self._active_run = run_id
        self._phase = phase
        self._streaming_text = False
        self._last_outcome = ""
        if emit_state:
            self._emit_state()
        return run_id

    def _launch_task(self, coro: Coroutine[Any, Any, None]) -> None:
        self._active_task = self._ensure_loop().create_task(coro)

    def _finish_run(self, run_id: int, generation: int) -> None:
        finish_run(self, run_id, generation)

    async def _apply_turn_event_state(
        self, run_id: int, event: Any, *, pause_on_error: bool
    ) -> None:
        await apply_turn_event_state(self, run_id, event, pause_on_error=pause_on_error)

    async def _on_turn_committed(
        self, run_id: int, generation: int, turn: TurnInput, stored: dict[str, Any], finished: Any
    ) -> None:
        await on_turn_committed(self, run_id, generation, turn, stored, finished)

    async def _on_persist_failed(self, run_id: int, err: SnowError) -> None:
        await on_persist_failed(self, run_id, err)

    def _is_run_active(self, run_id: int, generation: int) -> bool:
        return (
            not self._closed
            and generation == self._generation
            and self._active_run == run_id
        )

    def _background_manager(self) -> BackgroundCommandManager | None:
        mgr = getattr(self._session, "background", None)
        return mgr if mgr is not None else getattr(self._tools, "background", None)

    def _has_background_work(self) -> bool:
        mgr = self._background_manager()
        return mgr is not None and bool(mgr.has_running or mgr.has_pending_deliveries)

    def _has_pending_background(self) -> bool:
        mgr = self._background_manager()
        return mgr is not None and bool(mgr.has_pending_deliveries)

    def _requeue_unclaimed(self, notifications: tuple[BackgroundDelivery, ...]) -> None:
        mgr = self._background_manager()
        if mgr is not None and notifications:
            tok = object()
            mgr.claim_deliveries(tok, notifications)
            mgr.requeue_deliveries(tok)
        self._notifications_paused = True

    def _subscribe_background(self) -> None:
        self._unsubscribe_background()
        mgr = self._background_manager()
        if mgr is None:
            return
        gen = self._generation
        self._bg_unsubscribe = mgr.subscribe(
            lambda kind, payload: self._on_bg_thread_event(gen, kind, payload)
        )

    def _unsubscribe_background(self) -> None:
        if self._bg_unsubscribe is not None:
            self._bg_unsubscribe()
            self._bg_unsubscribe = None

    def _on_bg_thread_event(self, generation: int, kind: str, payload: Any) -> None:
        if self._closed or self._closing or generation != self._generation:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._handle_bg_event, generation, kind, payload)
                return
            except RuntimeError:
                pass
        self._handle_bg_event(generation, kind, payload)

    def _handle_bg_event(self, generation: int, kind: str, payload: Any) -> None:
        if self._closed or self._closing or generation != self._generation:
            return
        if kind == "completed" and isinstance(
            payload, (BackgroundNotification, SubagentNotification)
        ):
            if isinstance(payload, BackgroundNotification) and not self._inbox_paused:
                self._notifications_paused = False
            if (
                self._phase == "idle"
                and not self.turn_running
                and not self._notifications_paused
            ):
                self._emit_sync(BackgroundCompleted(self.session_id, payload))
                pump_next(self)
            else:
                self._emit_state()
            return
        self._emit_state()

    def _bind_interaction(self) -> None:
        self._unbind_interaction(cancel=False)
        if not self.capabilities.interactive:
            return
        channel = getattr(self._tools, "interaction", None)
        if not isinstance(channel, InteractionChannel):
            return
        gen = self._generation

        def _notify(req: InteractionRequest) -> None:
            self._on_interaction_thread_request(gen, req)

        self._interaction_channel = channel
        self._interaction_notify = _notify
        channel.bind(_notify)

    def _unbind_interaction(self, *, cancel: bool) -> None:
        channel = self._interaction_channel
        notify = self._interaction_notify
        self._interaction_channel = None
        self._interaction_notify = None
        self._pending_interaction = None
        if channel is None:
            return
        if cancel:
            channel.cancel()
        if notify is not None:
            channel.unbind(notify)

    def _on_interaction_thread_request(
        self, generation: int, request: InteractionRequest
    ) -> None:
        if self._closed or self._closing or generation != self._generation:
            raise RuntimeError("The runtime is closing.")
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("The runtime has no active event loop.")
        loop.call_soon_threadsafe(self._dispatch_interaction, generation, request)

    def _dispatch_interaction(self, generation: int, request: InteractionRequest) -> None:
        if self._closed or self._closing or generation != self._generation:
            channel = self._interaction_channel
            if channel is not None:
                channel.cancel()
            return
        self._pending_interaction = request
        self._emit_sync(InteractionRequested(self.session_id, request))
        self._emit_state()

    def _bind_session_inbox(self) -> None:
        checkpoint = (
            getattr(self._persistence, "checkpoint", None)
            if self._persistence is not None
            else None
        )
        if checkpoint is not None:
            self._session.checkpoint = checkpoint
        bind = getattr(self._session, "bind_inbox", None)
        if callable(bind):
            bind(self._inbox)

    def _set_tools_mode(self, mode: str) -> None:
        set_mode = getattr(self._tools, "set_mode", None)
        if callable(set_mode):
            set_mode(mode)

    def _refuse_goal_in_plan(self, action: str) -> None:
        if self.mode == PLAN:
            raise SnowError(
                "invalid_arguments",
                f"Plan mode is read-only: {action} a goal changes the workspace and runs"
                " check commands.",
                next_steps=("Press shift+tab to switch to Auto mode first.",),
            )

    def _pending_goal_prompt(self) -> str | None:
        pending = self.pending_request
        return pending.user_text if pending is not None and pending.owner == "goal" else None

    def _clear_goal_internal(self) -> None:
        self._goal = None
        self._goal_runner = None
        self._goal_check_progress = None

    def _terminate_all_background(self, *, reset: bool) -> None:
        mgr = self._background_manager()
        if mgr is not None:
            mgr.terminate_all(reset=reset)

    async def _close_subagents(self) -> None:
        close = getattr(self._session, "close_subagents", None)
        if callable(close):
            await close()

    def _reset_session_ephemeral_state(self) -> None:
        self._inbox_paused = False
        self._notifications_paused = False
        self._streaming_text = False
        self._awaiting_steered_reply = False
        self._last_outcome = ""
        self._model_wait = None
        self._tools_running.clear()
        self._usage_snapshot = None
        self._pending_interaction = None

    def _refresh_usage_snapshot(self) -> None:
        snapshot = getattr(self._session, "usage_snapshot", None)
        if snapshot is not None:
            self._usage_snapshot = snapshot

    def _current_usage(self) -> ContextUsageSnapshot | None:
        if self._usage_snapshot is not None:
            return self._usage_snapshot
        return getattr(self._session, "usage_snapshot", None)

    def _changed_files_from_tools(self) -> tuple[Any, ...]:
        fn = getattr(self._tools, "changed_files", None)
        return tuple(fn()) if callable(fn) else ()

    @staticmethod
    def _fresh_primer(tools: Any) -> str | None:
        primer_fn = getattr(tools, "primer", None)
        return primer_fn() if callable(primer_fn) else None


__all__ = ["AgentRuntime", "RuntimeObserver"]
