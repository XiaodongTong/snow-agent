"""Chat session and steer / queue turn lifecycle, driven by the host event loop."""

from __future__ import annotations

import inspect
import sqlite3
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ...core.agent_background import (
    BackgroundCommandInfo,
    BackgroundCommandManager,
    BackgroundDelivery,
    BackgroundNotification,
    SubagentNotification,
    background_delivery_id,
    format_background_notification,
)
from ...core.agent_events import (
    BackgroundNotificationDelivered,
    ModelRecoveryWait,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from ...core.agent_goal import (
    STOP_TURN_FAILED,
    STOP_USER_INTERRUPTED,
    STOP_USER_PAUSED,
    GoalBudget,
    GoalCheckFinished,
    GoalCheckStarted,
    GoalCriteria,
    GoalEvent,
    GoalReviewFinished,
    GoalReviewStarted,
    GoalRoundStarted,
    GoalSnapshot,
    GoalStarted,
    GoalStateChanged,
    GoalStateMachine,
    GoalWorkerEvent,
)
from ...core.agent_goal_verify import REVIEWER_PRIMER, GoalRunner, ReadOnlyAgentTools
from ...core.agent_inbox import Delivery, InboxItem, SessionInbox
from ...core.agent_models import (
    ModelEntry,
    ThinkingChoice,
    default_thinking,
    read_api_key,
)
from ...core.agent_plan import AUTO, PLAN, mode_of
from ...core.agent_recovery import PendingRequest, Recovery
from ...core.agent_usage import ContextUsageSnapshot
from ...core.errors import SnowError
from ...core.logutil import log_event

if TYPE_CHECKING:
    from ...core.agent_session_store import SessionStore
    from .turn_tail import TurnTail


class TurnPresentation(Protocol):
    """The transcript operations needed to present one active turn."""

    def begin_turn(self, text: str) -> None: ...
    async def show_event(self, event: TurnEvent) -> None: ...
    def finish_turn(self) -> None: ...


def _call_factory(
    factory: Callable[..., Any],
    entry: Any,
    tools: Any,
    thinking: Any,
    initial_history: tuple[Any, ...] = (),
    session_id: str | None = None,
) -> Any:
    """Invoke the injected session factory, passing accepted keyword args.

    Legacy factories keep their ``(entry, tools, thinking)`` shape; persisted
    history and the stable session id (OpenCode) pass only when accepted.
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: dict[str, Any] = {}
    if initial_history and "initial_history" in params:
        kwargs["initial_history"] = initial_history
    if session_id and "session_id" in params:
        kwargs["session_id"] = session_id
    if not kwargs:
        return factory(entry, tools, thinking)
    return factory(entry, tools, thinking, **kwargs)


def _persistence_session_id(persistence: Any) -> str | None:
    """The persisted session id, or ``None`` without persistence."""
    return getattr(persistence, "session_id", None)


def _resolved_thinking(
    entry: ModelEntry, thinking: ThinkingChoice | None
) -> ThinkingChoice | None:
    """A model with intensities always runs on one of them.

    Only a model without reasoning options sends no thinking parameters;
    there is no "provider default" the user could land on.
    """
    return default_thinking(entry) if thinking is None else thinking


def _default_reviewer_session(entry: Any, tools: Any) -> Any:
    """The real isolated reviewer session; tests inject their own factory."""
    from ...core.agent_loop import AgentSession

    return AgentSession(
        entry,
        tools,
        primer=REVIEWER_PRIMER,
    )


class ChatSession:
    """Own model selection, model history, and which turn can modify them."""

    def __init__(
        self,
        entry: ModelEntry,
        tools: Any,
        thinking: ThinkingChoice | None,
        session_factory: Callable[..., Any],
        *,
        presentation: TurnPresentation,
        start_worker: Callable[[Coroutine[Any, Any, None]], object],
        defer: Callable[[Callable[[], None]], object],
        changed: Callable[[], None],
        exit_chat: Callable[[], None],
        persistence: Any = None,
        initial_history: tuple[Any, ...] = (),
        reviewer_session_factory: Callable[[Any, Any], Any] | None = None,
        call_from_thread: Callable[..., Any] | None = None,
        transcript: TurnTail | None = None,
    ) -> None:
        self.entry = entry
        self.thinking = (
            thinking if getattr(persistence, "pending", None) is not None
            else _resolved_thinking(entry, thinking)
        )
        self._tools = tools
        self._session_factory = session_factory
        self._persistence = persistence
        self._reviewer_session_factory = (
            _default_reviewer_session
            if reviewer_session_factory is None
            else reviewer_session_factory
        )
        self._call_from_thread = call_from_thread
        self._inbox = SessionInbox()
        self.session = _call_factory(
            session_factory,
            entry,
            tools,
            self.thinking,
            initial_history,
            session_id=_persistence_session_id(persistence),
        )
        self._bind_inbox()
        self._presentation = presentation
        self._transcript = transcript
        self._start_worker = start_worker
        self._defer = defer
        self._changed = changed
        self._exit_chat = exit_chat

        self._active: object | None = None
        self._settled: object | None = None
        self._inbox_paused = False
        self._notifications_paused = False
        self.stopping = False
        self.streaming_text = False
        self.awaiting_steered_reply = False
        self.last_outcome = ""
        self.model_wait: Recovery | None = None
        self._tools_running: dict[str, str] = {}
        self._exit_pending = False
        #: Latest usage / context snapshot (events or the live session);
        #: ``None`` for sessions predating usage tracking.
        self.usage_snapshot: ContextUsageSnapshot | None = None
        #: Goal loop state (in-memory only; see core.agent_goal).
        self._goal: GoalStateMachine | None = None
        self._goal_runner: GoalRunner | None = None
        self.goal_check_progress: tuple[int, int] | None = None
        self._bg_unsubscribe: Callable[[], None] | None = None
        self._subscribe_background()

    @property
    def turn_running(self) -> bool:
        return self._active is not None

    @property
    def mode(self) -> str:
        """The session mode (``auto`` or ``plan``); the tool set keeps it."""
        return mode_of(self._tools)

    def switch_mode(self, mode: str, *, during_turn: bool = False) -> None:
        """Switch between Auto and Plan on the idle boundary, or inside the
        running turn when ``during_turn`` (an approved plan's handoff)."""
        switch = getattr(self.session, "set_mode", None)
        if callable(switch):
            switch(mode, during_turn=during_turn)
        else:
            self._set_tools_mode(mode)
        self._changed()

    def _set_tools_mode(self, mode: str) -> None:
        """Put the tool set in ``mode``; a new or resumed session starts in Auto."""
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

    @property
    def inbox(self) -> SessionInbox:
        """The shared steer / queue inbox feeding the active session."""
        return self._inbox

    @property
    def pending_items(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_items

    @property
    def pending_steers(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_steers

    @property
    def pending_queues(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_queues

    @property
    def has_pending_inbox(self) -> bool:
        return self._inbox.has_pending

    @property
    def inbox_paused(self) -> bool:
        """Whether the idle boundary holds deliveries after a stop or failure."""
        return self._inbox_paused

    # Back-compat aliases: the pre-steer FIFO queue surface. ``queued_messages``
    # lists every pending item's text (steers first), ``queue_paused`` is the
    # same pause flag under its old name.
    @property
    def queued_messages(self) -> tuple[str, ...]:
        return tuple(item.text for item in self._inbox.pending_items)

    @property
    def queue_paused(self) -> bool:
        return self._inbox_paused

    @queue_paused.setter
    def queue_paused(self, value: bool) -> None:
        self._inbox_paused = bool(value)

    @property
    def current_tool(self) -> str | None:
        return next(iter(self._tools_running.values()), None)

    # ---- background Bash commands ------------------------------------------------

    @property
    def background_manager(self) -> BackgroundCommandManager | None:
        mgr = getattr(self.session, "background", None)
        if mgr is not None:
            return mgr
        return getattr(self._tools, "background", None)

    @property
    def background_running_count(self) -> int:
        mgr = self.background_manager
        return mgr.running_count if mgr is not None else 0

    def running_background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self.background_manager
        return mgr.running_commands(include_output=include_output) if mgr is not None else ()

    def terminate_all_background(
        self, *, reset: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self.background_manager
        if mgr is None:
            return ()
        return mgr.terminate_all(reset=reset)

    def _subscribe_background(self) -> None:
        if self._bg_unsubscribe is not None:
            self._bg_unsubscribe()
            self._bg_unsubscribe = None
        mgr = self.background_manager
        if mgr is not None:
            self._bg_unsubscribe = mgr.subscribe(self._on_bg_thread_event)

    def _on_bg_thread_event(self, kind: str, payload: Any) -> None:
        if self._exit_pending:
            return
        dispatcher = self._call_from_thread
        if dispatcher is not None:
            try:
                dispatcher(self._handle_bg_event, kind, payload)
                return
            except RuntimeError:
                pass
        self._handle_bg_event(kind, payload)

    def _handle_bg_event(self, kind: str, payload: Any) -> None:
        if self._exit_pending:
            return
        if kind == "completed" and isinstance(
            payload, (BackgroundNotification, SubagentNotification)
        ):
            if isinstance(payload, BackgroundNotification) and not self._inbox_paused:
                self._notifications_paused = False
            if not self.turn_running and not self._notifications_paused:
                show_bg = getattr(self._presentation, "show_background_completed", None)
                if callable(show_bg):
                    show_bg(payload)
                self._start_next()
            else:
                self._changed()
            return
        self._changed()

    # ---- goal loop ------------------------------------------------------------------

    @property
    def goal_snapshot(self) -> GoalSnapshot | None:
        """The active goal's snapshot, or ``None`` when idle."""
        return self._goal.snapshot() if self._goal is not None else None

    @property
    def goal_running(self) -> bool:
        """Whether a goal loop is actively working or verifying."""
        return (
            self._goal_runner is not None
            and self._goal is not None
            and self._goal.status in ("working", "verifying")
        )

    @property
    def goal_active_elapsed(self) -> float | None:
        if self.goal_running and self._goal is not None:
            return self._goal.active_elapsed()
        return None

    @property
    def goal_pending_steering(self) -> tuple[str, ...]:
        return self._goal.pending_steering if self._goal is not None else ()

    def start_goal(self, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        """Start a new goal loop on the current session (round 1)."""
        if self._goal is not None and self._goal.status in ("working", "verifying", "paused"):
            # Checked before the running-turn guard: a running goal holds the
            # turn slot itself, and the useful answer is the conflicting goal.
            raise SnowError(
                "invalid_arguments",
                "A goal is already active; check its status, pause or clear it first.",
                next_steps=("/goal status · /goal pause · /goal clear",),
            )
        if self.turn_running:
            raise SnowError(
                "turn_in_progress",
                "A turn is running; stop it (ctrl+c) before starting a goal.",
            )
        if self.pending_request is not None:
            self._persistence.require_no_pending()
        self._refuse_goal_in_plan("starting")
        machine = GoalStateMachine(objective=objective, criteria=criteria, budget=budget)
        self._goal = machine
        self.goal_check_progress = None
        machine.start()
        self._start_goal_run("round")

    def pause_goal(self) -> None:
        """Request pausing the running goal (current step finishes interrupted)."""
        if not self.goal_running:
            raise SnowError("invalid_arguments", "No running goal to pause.")
        self.stopping = True
        assert self._goal_runner is not None
        if self.pending_request is not None:
            self._persistence.preserve_pending_on_cancel = True
        self._goal_runner.request_pause(STOP_USER_PAUSED)
        self._changed()

    def resume_goal(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
        steering: tuple[str, ...] = (),
    ) -> None:
        """Resume a paused goal, optionally extending budgets / adding steering."""
        machine = self._goal
        if machine is None or machine.status != "paused":
            raise SnowError("invalid_arguments", "No paused goal to resume.")
        if self.turn_running:
            raise SnowError(
                "turn_in_progress",
                "A manual turn is running; wait for it to finish before resuming.",
            )
        if self.pending_request is not None and self._pending_goal_prompt() is None:
            self._persistence.require_no_pending()
        self._refuse_goal_in_plan("resuming")
        if steering:
            machine.add_steering(steering)
            machine.intervened_while_paused = True
        mode = machine.resume(
            max_rounds=max_rounds,
            max_stalls=max_stalls,
            max_duration_seconds=max_duration_seconds,
        )
        self._start_goal_run(mode)

    def clear_goal(self) -> None:
        """Drop the goal state (paused / achieved / failed only)."""
        if self._goal is None:
            raise SnowError("invalid_arguments", "There is no goal to clear.")
        if self._goal.status in ("working", "verifying"):
            raise SnowError(
                "invalid_arguments",
                "The goal is still running; pause it (ctrl+c or /goal pause) first.",
            )
        self._goal = None
        self._goal_runner = None
        self.goal_check_progress = None

    def enqueue_goal_steering(self, text: str) -> None:
        """Queue one steering item for the running goal's next round."""
        if self._goal is None or not self.goal_running:
            raise SnowError("invalid_arguments", "No running goal to steer.")
        self._goal.add_steering((text,))
        self._changed()

    def recall_goal_steering(self) -> str | None:
        """Pop the last pending steering item back for editing."""
        machine = self._goal
        if machine is None or not machine.pending_steering:
            return None
        text = machine.pending_steering.pop()
        self._changed()
        return text

    def _start_goal_run(self, mode: str) -> None:
        machine = self._goal
        assert machine is not None
        try:
            api_key = read_api_key(self.entry)
        except SnowError as err:
            machine.pause(STOP_TURN_FAILED)
            self._post_error_line(f"goal stopped [{err.code}]: {err.message}", err)
            return
        runner = GoalRunner(
            machine=machine,
            worker_session=self.session,
            worker_api_key=api_key,
            workspace_root=getattr(self._tools, "root", Path.cwd()),
            reviewer_factory=self._build_reviewer_factory(machine),
            persist_turn=self._persist_finished_turn if self._persistence is not None else None,
            worker_turn=self._worker_stream if self._persistence is not None else None,
            pending_prompt=self._pending_goal_prompt,
        )
        self._goal_runner = runner
        self._inbox_paused = False
        ticket = self._active = object()
        self.streaming_text = False
        self.clear_outcome()
        self._changed()
        self._start_worker(self._run_goal(ticket, runner, mode))

    def _build_reviewer_factory(self, machine: GoalStateMachine) -> Any:
        if not machine.criteria.reviewer:
            return None

        def factory() -> tuple[Any, str]:
            assert self._goal is not None
            root = getattr(self._tools, "root", Path.cwd())
            entry = self.entry
            reviewer_model = machine.criteria.reviewer_model_id
            if reviewer_model:
                raise SnowError(
                    "invalid_arguments",
                    "/goal does not support a custom reviewer model; use the"
                    " current session model.",
                )
            tools = ReadOnlyAgentTools(root)
            session = self._reviewer_session_factory(entry, tools)
            return session, read_api_key(entry)

        return factory

    async def _run_goal(self, ticket: object, runner: GoalRunner, mode: str) -> None:
        if self._active is not ticket:
            return
        try:
            async for event in runner.run(mode):
                if self._active is not ticket:
                    return
                await self._present_goal_event(event)
        except Exception:  # noqa: BLE001 - the TUI must survive a broken goal run
            if self._active is ticket:
                machine = self._goal
                if machine is not None and machine.status in ("working", "verifying"):
                    machine.pause(STOP_TURN_FAILED)
                self._post_error_line(
                    "goal failed unexpectedly; it is paused (/goal resume retries).",
                    None,
                )
                if machine is not None:
                    self._goal_hook("goal_terminal", machine.snapshot())
        finally:
            if self._active is ticket:
                self._goal_runner = None
                self.goal_check_progress = None
                self._finish(ticket)

    def _goal_hook(self, name: str, *args: Any) -> None:
        hook = getattr(self._presentation, name, None)
        if callable(hook):
            hook(*args)

    async def _present_goal_event(self, event: GoalEvent) -> None:
        if isinstance(event, GoalStarted):
            self._begin_transcript()
            self._goal_hook("goal_started", event.snapshot)
        elif isinstance(event, GoalRoundStarted):
            self._begin_transcript(new_worker=True)
            self.goal_check_progress = None
            self.streaming_text = False
            self._goal_hook("goal_round_started", event.round_no, event.max_rounds, event.steering)
            self._changed()
        elif isinstance(event, GoalWorkerEvent):
            self._begin_transcript(new_worker=True)
            await self._present(event.event, self.entry.id)
        elif isinstance(event, GoalCheckStarted):
            self.goal_check_progress = (event.index, event.total)
            self._goal_hook(
                "goal_check_started", event.round_no, event.index, event.total, event.command
            )
            self._changed()
        elif isinstance(event, GoalCheckFinished):
            self._goal_hook("goal_check_result", event.index, event.total, event.outcome)
            self._changed()
        elif isinstance(event, GoalReviewStarted):
            self._goal_hook("goal_review_started", event.round_no, event.model_id)
            self._changed()
        elif isinstance(event, GoalReviewFinished):
            self._goal_hook("goal_review_verdict", event.round_no, event.verdict)
            self._changed()
        elif isinstance(event, GoalStateChanged):
            if event.snapshot.status in ("paused", "achieved", "failed"):
                self._goal_hook("goal_terminal", event.snapshot)
            self._changed()

    def clear_outcome(self) -> None:
        self.last_outcome = ""

    def _bind_inbox(self) -> None:
        """Share the inbox with a rebuilt loop session (best effort)."""
        bind = getattr(self.session, "bind_inbox", None)
        if callable(bind):
            bind(self._inbox)

    def submit(
        self,
        text: str,
        *,
        delivery: Delivery = "queue",
        resume_if_paused: bool = True,
        task_text: str | None = None,
    ) -> InboxItem | None:
        """Enqueue one input; starts the next turn from the idle boundary.

        The loop incorporates steer items into the running turn as soon as
        the history is safe. Queue items stay pending until the turn ends.
        An idle (non-running) submission clears the pause flag and
        starts immediately unless ``resume_if_paused`` is False, so callers
        can keep a paused inbox paused while the user reorganizes it.

        ``task_text`` is what the model receives instead of ``text``: an
        explicit ``/{skill-name}`` command keeps the typed command for the
        transcript, the pending preview and the recall, while the model
        gets the command plus the loaded skill body.
        """
        if self._exit_pending:
            return None
        goal = self._goal
        if goal is not None and self.goal_running:
            # Goal steering: plain input feeds the loop's next round instead
            # of the FIFO inbox; the goal presents its own progress.
            goal.add_steering((task_text or text,))
            log_event("agent_goal_steering_enqueued", pending=len(goal.pending_steering))
            self._changed()
            return None
        if goal is not None and goal.status == "paused":
            # Manual intervention while paused keeps the goal untouched and
            # marks the pause as intervened (resume starts a fresh round).
            goal.intervened_while_paused = True
        item = self._inbox.enqueue(text, delivery, task_text=task_text)
        log_event(
            "agent_inbox_enqueued",
            delivery=item.delivery,
            pending_steers=len(self._inbox.pending_steers),
            pending_queues=len(self._inbox.pending_queues),
        )
        if not self.turn_running and resume_if_paused:
            self._inbox_paused = False
            self._notifications_paused = False
        self._start_next()
        return item

    def submit_steer(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        """Submit on the steer channel (mid-turn correction or next turn)."""
        return self.submit(text, delivery="steer", resume_if_paused=resume_if_paused)

    def submit_queue(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        """Submit on the queue channel (delivered after the current turn)."""
        return self.submit(text, delivery="queue", resume_if_paused=resume_if_paused)

    def promote_queued(self, *, latest: bool = False) -> InboxItem | None:
        """Promote a queued item, using the newest for a repeated enter."""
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
            self._start_next()
        return item

    def resume(self) -> None:
        if self.turn_running:
            return
        mgr = self.background_manager
        has_bg = mgr is not None and mgr.has_pending_deliveries
        if (self._inbox_paused and self._inbox) or (self._notifications_paused and has_bg):
            self._inbox_paused = False
            self._notifications_paused = False
            self._start_next()

    def recall_pending(self) -> InboxItem | None:
        """Pop the most recently submitted pending item back for editing."""
        item = self._inbox.recall_latest()
        if item is not None:
            if not self._inbox and not self.turn_running:
                self._inbox_paused = False
            log_event(
                "agent_inbox_recalled",
                pending_steers=len(self._inbox.pending_steers),
                pending_queues=len(self._inbox.pending_queues),
            )
            self._changed()
        return item

    def recall_queued(self) -> str | None:
        """Back-compat wrapper returning only the recalled text."""
        steering = self.recall_goal_steering()
        if steering is not None:
            return steering
        item = self.recall_pending()
        return item.text if item is not None else None

    @property
    def pending_request(self) -> PendingRequest | None:
        return getattr(self._persistence, "pending", None)

    @property
    def request_paused(self) -> bool:
        """A model request is paused in recovery: the next steer resumes it."""
        return self.pending_request is not None and not self.turn_running

    def retry_model_request(self, *, automatic: bool = False) -> None:
        pending = self.pending_request
        if pending is None or self.turn_running:
            if automatic:
                return
            raise SnowError("model_recovery_not_found", "No paused model request to retry.")
        if automatic and not pending.recovery.waiting:
            self._changed()
            return
        if pending.owner == "goal" and self._goal is not None:
            self.resume_goal()
            return
        ticket = self._active = object()
        self.clear_outcome()
        self._inbox_paused = False
        self._notifications_paused = False
        self._begin_transcript()
        self._presentation.begin_turn(pending.user_text)
        self._changed()
        self._start_worker(self._run_turn(ticket, pending.user_text, resume=True))

    def cancel_model_request(self) -> None:
        if self.pending_request is None:
            raise SnowError("model_recovery_not_found", "No pending model request to cancel.")
        if self.turn_running:
            self.request_stop()
            return
        self._persistence.save_pending(None)
        self._inbox_paused = True
        self.last_outcome = "cancelled"
        self._changed()

    def _worker_stream(self, text: str, key: str, **kwargs: Any) -> Any:
        pending = self.pending_request
        return self._persistence.run_turn(
            self.session, text, key, owner="goal", resume=pending is not None, **kwargs
        )

    def _pending_goal_prompt(self) -> str | None:
        pending = self.pending_request
        return pending.user_text if pending is not None and pending.owner == "goal" else None

    def request_stop(self) -> None:
        if self.goal_running:
            if self.stopping:
                return
            self.stopping = True
            assert self._goal_runner is not None
            self._goal_runner.request_pause(STOP_USER_INTERRUPTED)
            self._changed()
            return
        if self.stopping or not (self.turn_running or self.has_running_subagents):
            return
        self.stopping = self.turn_running
        self._inbox_paused = True
        if self.has_running_subagents:
            self._notifications_paused = True
        try:
            self.session.cancel()
        except Exception:  # noqa: BLE001 - cancel must never break the TUI
            pass
        self._changed()

    def request_exit(self, *, immediate: bool = False) -> None:
        self._exit_pending = True
        if self.turn_running:
            if self.pending_request is not None:
                self._persistence.preserve_pending_on_cancel = True
            self.request_stop()
        if immediate or not self.turn_running:
            self._settled = None
            self.terminate_all_background()
            self._exit_chat()

    @property
    def has_running_subagents(self) -> bool:
        return bool(getattr(self.session, "has_running_subagents", False))

    async def _close_subagents(self) -> None:
        close = getattr(self.session, "close_subagents", None)
        if callable(close):
            await close()

    def after_subagent_shutdown(self, callback: Callable[[], None]) -> bool:
        """Defer a session switch until the old descendants have unwound."""
        if not self.has_running_subagents:
            return False
        ticket = self._active = object()

        async def switch() -> None:
            try:
                await self._close_subagents()
            finally:
                if self._active is ticket:
                    self._active = None
                    self.stopping = False
            if not self._exit_pending:
                callback()
                self._start_next()

        self._start_worker(switch())
        return True

    async def shutdown(self) -> None:
        """Invalidate any posted continuation before the UI is removed."""
        self._exit_pending = True
        self._settled = None
        self._active = None
        if self._bg_unsubscribe is not None:
            self._bg_unsubscribe()
            self._bg_unsubscribe = None
        await self._close_subagents()
        self.terminate_all_background()
        if self._persistence is not None:
            self._persistence.close()

    def clear_context(self) -> None:
        self.start_new_session()

    def start_new_session(self) -> None:
        """Replace the conversation with a fresh unsaved session (/new, /clear).

        The persistence controller releases the old session's lock first and
        records a fresh unsaved session id; whatever was already stored stays
        on disk untouched. An active goal and any running background commands
        are cleared/terminated with the session, and the mode returns to Auto.
        """
        self._set_tools_mode(AUTO)
        self._clear_goal_on_switch()
        self.terminate_all_background(reset=True)
        if self._persistence is not None:
            self._persistence.switch_to_new()
        self.session = _call_factory(
            self._session_factory,
            self.entry,
            self._tools,
            self.thinking,
            session_id=_persistence_session_id(self._persistence),
        )
        self._bind_inbox()
        self._subscribe_background()
        self._inbox_paused = False
        self._notifications_paused = False
        self.usage_snapshot = None

    def load_resumed_session(
        self, entry: ModelEntry, thinking: ThinkingChoice | None, history: tuple[Any, ...]
    ) -> None:
        """Adopt a resumed session: rebuild the loop with the loaded history in Auto mode."""
        self._set_tools_mode(AUTO)
        self._clear_goal_on_switch()
        self.terminate_all_background(reset=True)
        if self.pending_request is None:
            thinking = _resolved_thinking(entry, thinking)
        self.session = _call_factory(
            self._session_factory,
            entry,
            self._tools,
            thinking,
            tuple(history),
            session_id=_persistence_session_id(self._persistence),
        )
        self._bind_inbox()
        self._subscribe_background()
        self.entry = entry
        self.thinking = thinking
        self._inbox_paused = False
        self._notifications_paused = False
        self.usage_snapshot = None

    def switch_model(self, entry: ModelEntry, thinking: ThinkingChoice | None) -> bool:
        thinking = _resolved_thinking(entry, thinking)
        if entry.id == self.entry.id and thinking == self.thinking:
            return False
        switch = getattr(self.session, "switch_model", None)
        if callable(switch):
            switch(entry, thinking=thinking)
        else:
            self.session = _call_factory(
                self._session_factory,
                entry,
                self._tools,
                thinking,
                session_id=_persistence_session_id(self._persistence),
            )
            self._bind_inbox()
        self.entry = entry
        self.thinking = thinking
        if self._persistence is not None:
            try:
                self._persistence.sync_model(entry, thinking)
            except SnowError as err:
                self._post_error_line(
                    f"session model sync failed [{err.code}]: {err.message}", err
                )
            pending = self.pending_request
            if pending is not None:
                # The paused request continues on the new model: the previous
                # model's quota deadline and retry budget no longer apply.
                try:
                    self._persistence.save_pending(
                        replace(
                            pending,
                            recovery=replace(
                                pending.recovery, retry_at=None, short_attempts=0,
                                short_seconds=0, deferred=(),
                            ),
                        )
                    )
                except SnowError as err:
                    self._post_error_line(
                        f"session persist failed [{err.code}]: {err.message}", err
                    )
        self._refresh_usage_snapshot()
        return True

    def _clear_goal_on_switch(self) -> None:
        """A /new, /clear or /resume switch drops the in-memory goal state."""
        if self._goal is None:
            return
        self._goal = None
        self._goal_runner = None
        self.goal_check_progress = None
        post = getattr(self._presentation, "post_line", None)
        if callable(post):
            post("goal cleared with session switch.", "note")

    def _refresh_usage_snapshot(self) -> None:
        """Adopt the live session's snapshot (fresh ratio after a model swap)."""
        snapshot = getattr(self.session, "usage_snapshot", None)
        if snapshot is not None:
            self.usage_snapshot = snapshot

    def _start_next(self) -> None:
        if self._exit_pending or self.turn_running or self._settled is not None:
            self._changed()
            return
        if self.pending_request is not None:
            # The paused request waits for /retry; a steer resumes it now.
            if not self._inbox_paused and self._inbox.has_steers:
                try:
                    self.retry_model_request()
                except SnowError as err:
                    self._post_error_line(err.message, err)
            self._changed()
            return
        mgr = self.background_manager
        goal_paused = self._goal is not None and self._goal.status == "paused"
        user_ready = (not self._inbox_paused) and self._inbox.has_pending
        bg_ready = (
            (not goal_paused)
            and (not self._notifications_paused)
            and mgr is not None
            and mgr.has_pending_deliveries
        )
        if not user_ready and not bg_ready:
            self._changed()
            return
        pick_bg = False
        if bg_ready and not user_ready:
            pick_bg = True
        elif bg_ready and user_ready and not self._inbox.has_steers:
            next_bg = mgr.peek_next_delivery() if mgr is not None else None
            next_queue = self._inbox.pending_queues[0] if self._inbox.pending_queues else None
            if next_bg is not None and next_queue is not None and next_bg.seq < next_queue.id:
                pick_bg = True

        if pick_bg and mgr is not None:
            notif = mgr.pop_next_delivery()
            if notif is None:
                self._changed()
                return
            ticket = self._active = object()
            self.streaming_text = False
            self.clear_outcome()
            self._changed()
            self._start_worker(self._run_background_turn(ticket, notif))
            return

        item = self._inbox.pop_next_turn()
        if item is None:
            self._changed()
            return
        ticket = self._active = object()
        self.streaming_text = False
        self.clear_outcome()
        self._begin_transcript()
        self._presentation.begin_turn(item.text)
        self._changed()
        self._start_worker(self._run_turn(ticket, item.text, item.model_text()))

    async def _run_background_turn(
        self, ticket: object, notif: BackgroundDelivery
    ) -> None:
        """Deliver one background completion while idle as a new turn."""
        if self._active is not ticket:
            return
        model = self.entry.id
        mgr = self.background_manager
        notif_text = format_background_notification(notif)
        self._begin_transcript()
        show_bg = getattr(self._presentation, "show_background_completed", None)
        if callable(show_bg):
            show_bg(notif)
        log_event("agent_turn_start", model=model, background_id=background_delivery_id(notif))

        def _requeue_unclaimed() -> None:
            if mgr is not None:
                tok = object()
                mgr.claim_deliveries(tok, (notif,))
                mgr.requeue_deliveries(tok)
            self._notifications_paused = True

        try:
            if self.stopping:
                _requeue_unclaimed()
                await self._present(
                    TurnCancelled((), rolled_back_notifications=(notif,)), model
                )
                return
            try:
                api_key = read_api_key(self.entry)
            except SnowError as err:
                _requeue_unclaimed()
                await self._present(
                    TurnFailed(
                        err.code,
                        err.message,
                        tuple(err.next_steps or ()),
                        (),
                        rolled_back_notifications=(notif,),
                    ),
                    model,
                    pause_on_error=bool(self._inbox),
                )
                return
            claimed = False
            try:
                claimed = True
                stream = (
                    self._persistence.run_turn(
                        self.session, notif_text, api_key, initial_notifications=(notif,)
                    ) if self._persistence is not None else self.session.run_turn(
                        notif_text, api_key, initial_notifications=(notif,)
                    )
                )
                async for event in stream:
                    if self._active is not ticket:
                        return
                    await self._present(event, model)
                    if isinstance(event, TurnFinished):
                        self._persist_finished_turn(notif_text, event)
            except Exception:  # noqa: BLE001 - the TUI must survive a broken turn
                if not claimed:
                    _requeue_unclaimed()
                else:
                    self._notifications_paused = True
                if self._active is ticket:
                    await self._present(
                        TurnFailed(
                            "model_request_failed",
                            "The turn failed unexpectedly.",
                            ("Retry the task; if it persists, switch models.",),
                            (),
                            rolled_back_notifications=(notif,),
                        ),
                        model,
                    )
        finally:
            if self._active is ticket:
                self._finish(ticket)

    async def _run_turn(
        self, ticket: object, text: str, model_text: str | None = None, *, resume: bool = False
    ) -> None:
        """Run one turn: ``text`` is shown and stored, ``model_text`` is sent."""
        if self._active is not ticket:
            return
        model = self.entry.id
        log_event("agent_turn_start", model=model)
        try:
            if self.stopping:
                await self._present(TurnCancelled(()), model)
                return
            try:
                api_key = read_api_key(self.entry)
            except SnowError as err:
                await self._present(
                    TurnFailed(err.code, err.message, tuple(err.next_steps or ()), ()),
                    model,
                    # A pending inbox must not ride a key failure into an
                    # auto-retry loop; without one, keep the old no-pause
                    # behaviour so an empty idle state stays explorable.
                    pause_on_error=bool(self._inbox),
                )
                return
            try:
                stream = (
                    self._persistence.run_turn(
                        self.session, text, api_key, model_text=model_text, resume=resume
                    ) if self._persistence is not None else self.session.run_turn(
                        model_text or text, api_key
                    )
                )
                async for event in stream:
                    if self._active is not ticket:
                        return
                    await self._present(event, model)
                    if isinstance(event, TurnFinished):
                        self._persist_finished_turn(text, event, recovered=resume)
            except SnowError as err:
                if self._active is ticket:
                    failure = TurnFailed(err.code, err.message, err.next_steps, ())
                    await self._present(failure, model)
            except Exception:  # noqa: BLE001 - the TUI must survive a broken turn
                if self._active is ticket:
                    await self._present(
                        TurnFailed(
                            "model_request_failed",
                            "The turn failed unexpectedly.",
                            ("Retry the task; if it persists, switch models.",),
                            (),
                        ),
                        model,
                    )
        finally:
            if self._active is ticket:
                self._finish(ticket)

    def _begin_transcript(self, *, new_worker: bool = False) -> None:
        if self._transcript is not None:
            self._transcript.begin_capture(new_worker=new_worker)

    def _persist_finished_turn(
        self, text: str, event: TurnFinished, *, recovered: bool = False
    ) -> None:
        """Commit one finished turn to the session store (never silently)."""
        persistence = self._persistence
        if persistence is None:
            return
        capture = None
        if self._transcript is not None:
            if self._goal_runner is None:
                capture = self._transcript.end_capture()
            else:
                # The check and review rows that follow belong to this Worker.
                capture = self._transcript.active_capture
        try:
            stored = persistence.commit_finished_turn(
                self.session,
                user_text=text,
                reply=event.reply,
                files=event.files,
                entry=self.entry,
                thinking=self.thinking,
                transcript=capture.render() if capture is not None and not recovered else None,
            )
            if capture is not None and not recovered:
                store = persistence.store
                session_id, turn_no = stored["session_id"], stored["turn_no"]
                capture.save = lambda rendered: self._update_turn_transcript(
                    store, session_id, turn_no, rendered
                )
        except SnowError as err:
            self._post_error_line(
                f"session persist failed [{err.code}]: {err.message}", err
            )
        except Exception:  # noqa: BLE001 - a broken save must not kill the TUI
            self._post_error_line(
                "session persist failed: the finished turn could not be saved.",
                None,
            )

    def _update_turn_transcript(
        self, store: SessionStore, session_id: str, turn_no: int, rendered: str
    ) -> None:
        try:
            store.update_turn_transcript(session_id, turn_no, rendered)
        except (OSError, SnowError, sqlite3.Error):
            self._post_error_line("session persist failed: chat view could not be saved.", None)

    def _post_error_line(self, text: str, err: SnowError | None) -> None:
        """Post an error line through the presentation when it supports it."""
        post = getattr(self._presentation, "post_line", None)
        if not callable(post):
            return
        steps = " ".join(err.next_steps or ()) if err is not None else ""
        message = f"{text}  next: {steps}" if steps else text
        post(message, "error")

    async def _present(
        self,
        event: TurnEvent,
        model: str,
        *,
        pause_on_error: bool = True,
    ) -> None:
        outcome = None
        if isinstance(event, (ThinkingDelta, TextDelta)):
            streaming_text = isinstance(event, TextDelta)
            if self.streaming_text != streaming_text:
                self.streaming_text = streaming_text
                self._changed()
        elif isinstance(event, ModelRecoveryWait):
            self.model_wait = event.recovery
            self._changed()
        elif isinstance(event, UsageUpdated):
            self.usage_snapshot = event.snapshot
            self._changed()
        elif isinstance(event, ToolCallStarted):
            self._tools_running[event.call_id] = event.name
            self._changed()
        elif isinstance(event, ToolCallFinished):
            self._tools_running.pop(event.call_id, None)
            self.streaming_text = False
            self._changed()
        elif isinstance(event, SteerInjected):
            # Keep steering visible after the pending preview clears.
            self.streaming_text = False
            self.awaiting_steered_reply = True
            log_event("agent_steer_injected", model=model, count=len(event.items))
            self._changed()
        elif isinstance(event, BackgroundNotificationDelivered):
            log_event("agent_bg_delivered", model=model, count=len(event.notifications))
            self._changed()
        elif isinstance(event, TurnFinished):
            outcome = "finished"
            self.clear_outcome()
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        elif isinstance(event, TurnFailed):
            outcome = self.last_outcome = "failed"
            self._inbox_paused |= pause_on_error
            if getattr(event, "rolled_back_notifications", ()):
                self._notifications_paused = True
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        elif isinstance(event, TurnCancelled):
            outcome = self.last_outcome = "cancelled"
            if getattr(event, "rolled_back_notifications", ()):
                self._notifications_paused = True
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        await self._presentation.show_event(event)
        if self.awaiting_steered_reply and getattr(self._presentation, "reply_visible", False):
            self.awaiting_steered_reply = False
            self._changed()
        if isinstance(event, TurnFailed):
            log_event(
                "agent_turn_end",
                model=model,
                outcome=outcome,
                code=event.code,
                rolled_back_steers=len(event.rolled_back_steers) or None,
            )
        elif isinstance(event, TurnCancelled):
            log_event(
                "agent_turn_end",
                model=model,
                outcome=outcome,
                rolled_back_steers=len(event.rolled_back_steers) or None,
            )
        elif outcome is not None:
            log_event("agent_turn_end", model=model, outcome=outcome)

    def _finish(self, ticket: object) -> None:
        try:
            self._presentation.finish_turn()
        finally:
            if self._transcript is not None:
                self._transcript.end_capture(sync=True)
            self._active = None
            self._settled = ticket
            self.stopping = False
            self._tools_running.clear()
            self.awaiting_steered_reply = False
            self.model_wait = None
            self._changed()
            # Only the continuation for this worker releases the FIFO. If a
            # keypress arrives first, submit() appends behind existing drafts.
            self._defer(lambda: self._after_turn(ticket))

    def _after_turn(self, ticket: object) -> None:
        if self._settled is not ticket:
            return
        self._settled = None
        if self._exit_pending:
            self.terminate_all_background()
            self._exit_chat()
        else:
            self._start_next()
