"""Thin TUI event & view adapter over :class:`snow_agent.core.agent_runtime.AgentRuntime`."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from ...core.agent_background import BackgroundCommandInfo, SubagentInfo
from ...core.agent_events import TurnCancelled, TurnEvent, TurnFailed, TurnFinished
from ...core.agent_goal import (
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
    GoalWorkerEvent,
)
from ...core.agent_inbox import Delivery, InboxItem
from ...core.agent_models import ModelEntry, ModelsConfig, ThinkingChoice
from ...core.agent_notify import ChatNotifications, notify_chat_goal, notify_chat_turn
from ...core.agent_plan import InteractionRequest
from ...core.agent_recovery import PendingRequest, Recovery
from ...core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    AgentRuntime,
    BackgroundCompleted,
    ForkTurnItem,
    GoalEventObserved,
    InteractionRequested,
    ModelSwitchResult,
    RuntimeEvent,
    RuntimeNote,
    RuntimeSnapshot,
    RuntimeSpec,
    SessionInfo,
    SessionSwitched,
    StateChanged,
    SteersSettled,
    SubmitResult,
    TurnCommitted,
    TurnEnded,
    TurnEventObserved,
    TurnPersistenceFailed,
    TurnStarted,
    WorktreeChanged,
)
from ...core.agent_usage import ContextUsageSnapshot
from ...core.agent_worktree import EnsuredWorktree, WorktreeContext
from ...core.errors import SnowError

if TYPE_CHECKING:
    from ...core.chat_connection import ChatConnection
    from .turn_tail import TurnTail


class TurnPresentation(Protocol):
    """The transcript operations needed to present one active turn."""

    def begin_turn(self, text: str) -> None: ...
    def show_total_time(self, elapsed: float) -> None: ...
    def settle_steers(self) -> None: ...
    async def show_event(self, event: TurnEvent) -> None: ...
    def finish_turn(self) -> None: ...


class ChatSession:
    """Adapt :class:`AgentRuntime` events and commands to the Textual chat UI."""

    def __init__(
        self,
        entry: ModelEntry | None = None,
        tools: Any = None,
        thinking: ThinkingChoice | None = None,
        session_factory: Callable[..., Any] | None = None,
        *,
        runtime: AgentRuntime | ChatConnection | None = None,
        presentation: TurnPresentation,
        changed: Callable[[], None],
        exit_chat: Callable[[], None],
        persistence: Any = None,
        initial_history: tuple[Any, ...] = (),
        reviewer_session_factory: Callable[[Any, Any], Any] | None = None,
        transcript: TurnTail | None = None,
        entries: tuple[ModelEntry, ...] = (),
        config_path: Path | None = None,
        default_model_id: str | None = None,
        initial_turns: tuple[Any, ...] = (),
        total_turns: int = 0,
        startup_notes: tuple[str, ...] = (),
        on_interaction: Callable[[InteractionRequest], None] | None = None,
        on_worktree_changed: Callable[[WorktreeChanged], None] | None = None,
    ) -> None:
        if runtime is None:
            assert entry is not None
            runtime = AgentRuntime.open(
                RuntimeSpec(
                    capabilities=INTERACTIVE_CAPABILITIES,
                    entries=tuple(entries),
                    entry=entry,
                    thinking=thinking,
                    tools=tools,
                    persistence=persistence,
                    use_persistence=persistence is not None,
                    session_factory=session_factory,
                    reviewer_session_factory=reviewer_session_factory,
                    initial_history=tuple(initial_history),
                    initial_turns=tuple(initial_turns),
                    total_turns=int(total_turns),
                    startup_notes=tuple(startup_notes),
                    config_path=config_path,
                    default_model_id=default_model_id,
                )
            )
        self.runtime = runtime
        self.hosted = getattr(runtime, "hosted", False)
        self._presentation = presentation
        self._transcript = transcript
        self._changed = changed
        self._exit_chat = exit_chat
        self.on_interaction = on_interaction
        self.on_worktree_changed = on_worktree_changed
        self._exit_pending = False
        self._turn_started_at: float | None = None
        self._sync_turn_started_at()
        self._local_notifications = None if self.hosted else ChatNotifications()
        if self.hosted:
            runtime.on_notify = self._notify
        self._usage_override: ContextUsageSnapshot | None = None
        self._thinking_override: ThinkingChoice | None = None
        self._unsubscribe = self.runtime.subscribe(self._on_runtime_event)

    def attach_loop(self) -> None:
        self.runtime.attach_loop()

    def snapshot(self) -> RuntimeSnapshot:
        return self.runtime.snapshot()

    # ---- read-only state views (delegated to runtime) ------------------------------

    @property
    def entry(self) -> ModelEntry:
        return self.runtime.entry

    @property
    def thinking(self) -> ThinkingChoice | None:
        return (
            self._thinking_override
            if self._thinking_override is not None
            else self.runtime.thinking
        )

    @thinking.setter
    def thinking(self, value: ThinkingChoice | None) -> None:
        self._thinking_override = value

    @property
    def session_id(self) -> str | None:
        return self.runtime.session_id

    @property
    def persisted(self) -> bool:
        return self.runtime.snapshot().persisted

    @property
    def turn_count(self) -> int:
        return self.runtime.snapshot().turn_count

    @property
    def info(self) -> SessionInfo:
        return self.runtime.info

    @property
    def workspace(self) -> Path:
        return self.runtime.cwd

    @property
    def worktree(self) -> WorktreeContext | None:
        return self.runtime.worktree

    @property
    def mode(self) -> str:
        return self.runtime.mode

    @property
    def turn_running(self) -> bool:
        return self.runtime.turn_running

    @property
    def turn_elapsed(self) -> float | None:
        return getattr(self.runtime, "turn_elapsed", None)

    def _sync_turn_started_at(self) -> None:
        elapsed = self.turn_elapsed
        if elapsed is not None and self.task_active:
            self._turn_started_at = monotonic() - float(elapsed)
        else:
            self._turn_started_at = None

    @property
    def stopping(self) -> bool:
        return self.runtime.snapshot().stopping

    @property
    def streaming_text(self) -> bool:
        return self.runtime.snapshot().streaming_text

    @property
    def streaming_thinking(self) -> bool:
        return self.runtime.snapshot().streaming_thinking

    @property
    def awaiting_steered_reply(self) -> bool:
        return self.runtime.snapshot().awaiting_steered_reply

    @property
    def last_outcome(self) -> str:
        return self.runtime.snapshot().last_outcome

    @property
    def model_wait(self) -> Recovery | None:
        return self.runtime.snapshot().model_wait

    @property
    def current_tool(self) -> str | None:
        return self.runtime.snapshot().current_tool

    @property
    def pending_items(self) -> tuple[InboxItem, ...]:
        return self.runtime.snapshot().pending_items

    @property
    def pending_steers(self) -> tuple[InboxItem, ...]:
        return self.runtime.snapshot().pending_steers

    @property
    def pending_queues(self) -> tuple[InboxItem, ...]:
        return self.runtime.snapshot().pending_queues

    @property
    def inbox_paused(self) -> bool:
        return self.runtime.snapshot().inbox_paused

    @property
    def queued_messages(self) -> tuple[str, ...]:
        return tuple(item.text for item in self.pending_items)

    @property
    def queue_paused(self) -> bool:
        return self.inbox_paused

    @property
    def pending_request(self) -> PendingRequest | None:
        return self.runtime.pending_request

    @property
    def request_paused(self) -> bool:
        return self.runtime.request_paused

    @property
    def pending_interaction(self) -> InteractionRequest | None:
        return self.runtime.snapshot().interaction

    @property
    def usage_snapshot(self) -> ContextUsageSnapshot | None:
        if self._usage_override is not None:
            return self._usage_override
        return self.runtime.snapshot().usage

    @usage_snapshot.setter
    def usage_snapshot(self, value: ContextUsageSnapshot | None) -> None:
        self._usage_override = value

    @property
    def orphaned_background(self) -> tuple[tuple[str, str], ...]:
        return self.runtime.snapshot().orphaned_background

    @property
    def has_background_support(self) -> bool:
        return self.runtime.has_background_support

    @property
    def background_running_count(self) -> int:
        return self.runtime.snapshot().background_running_count

    @property
    def has_running_subagents(self) -> bool:
        return self.runtime.has_running_subagents

    @property
    def running_subagents(self) -> tuple[SubagentInfo, ...]:
        if not hasattr(self.runtime, "snapshot"):
            return ()
        return getattr(self.runtime.snapshot(), "running_subagents", ())

    @property
    def waiting_for_subagents(self) -> bool:
        if hasattr(self.runtime, "snapshot"):
            return bool(getattr(self.runtime.snapshot(), "waiting_for_subagents", False))
        return bool(getattr(self.runtime, "waiting_for_subagents", False))

    @property
    def task_active(self) -> bool:
        return self.turn_running or self.waiting_for_subagents

    @property
    def has_live_strip(self) -> bool:
        return self.background_running_count > 0 or bool(self.running_subagents)

    @property
    def goal_snapshot(self) -> GoalSnapshot | None:
        return self.runtime.snapshot().goal

    @property
    def goal_running(self) -> bool:
        return self.runtime.goal_running

    @property
    def goal_active_elapsed(self) -> float | None:
        return self.runtime.snapshot().goal_active_elapsed

    @property
    def goal_check_progress(self) -> tuple[int, int] | None:
        return self.runtime.snapshot().goal_check_progress

    # ---- control methods (delegated to runtime) ------------------------------------

    def clear_outcome(self) -> None:
        self.runtime.clear_outcome()

    def list_skills(self) -> Any:
        return self.runtime.list_skills()

    def try_submit_skill(self, text: str) -> SubmitResult:
        return self.runtime.try_submit_skill(text)

    def submit(
        self,
        text: str,
        *,
        delivery: Delivery = "queue",
        resume_if_paused: bool = True,
        task_text: str | None = None,
    ) -> InboxItem | None:
        if self._exit_pending:
            return None
        result = self.runtime.submit(
            text,
            delivery=delivery,
            resume_if_paused=resume_if_paused,
            task_text=task_text,
            resolve_skill=task_text is None,
        )
        return result.item

    def submit_steer(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        return self.submit(text, delivery="steer", resume_if_paused=resume_if_paused)

    def submit_queue(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        return self.submit(text, delivery="queue", resume_if_paused=resume_if_paused)

    def promote_queued(self, *, latest: bool = False) -> InboxItem | None:
        return self.runtime.promote(latest=latest)

    def resume(self) -> None:
        self.runtime.resume_inbox()

    def recall_queued(self) -> str | None:
        return self.runtime.recall_text()

    def switch_mode(self, mode: str, *, during_turn: bool = False) -> None:
        self.runtime.set_mode(mode, during_turn=during_turn)

    def respond_interaction(self, request_id: int, result: dict[str, Any] | None) -> bool:
        return self.runtime.respond_interaction(request_id, result)

    def switch_model(
        self,
        entry: ModelEntry,
        thinking: ThinkingChoice | None = None,
        *,
        remember_default: bool = False,
    ) -> bool:
        self._usage_override = None
        self._thinking_override = None
        res = self.runtime.switch_model(entry, thinking, remember_default=remember_default)
        return res.changed

    def switch_model_result(
        self,
        entry: ModelEntry,
        thinking: ThinkingChoice | None = None,
        *,
        remember_default: bool = True,
    ) -> ModelSwitchResult:
        self._usage_override = None
        self._thinking_override = None
        return self.runtime.switch_model(entry, thinking, remember_default=remember_default)

    def update_entries(self, entries: tuple[ModelEntry, ...]) -> None:
        self.runtime.update_entries(entries)

    def start_goal(self, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        self.runtime.start_goal(objective, criteria, budget)

    def pause_goal(self) -> None:
        self.runtime.pause_goal()

    def resume_goal(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
        steering: tuple[str, ...] = (),
    ) -> None:
        self.runtime.resume_goal(
            max_rounds=max_rounds,
            max_stalls=max_stalls,
            max_duration_seconds=max_duration_seconds,
            steering=steering,
        )

    def clear_goal(self) -> None:
        self.runtime.clear_goal()

    def enqueue_goal_steering(self, text: str) -> None:
        self.runtime.enqueue_goal_steering(text)

    def recall_goal_steering(self) -> str | None:
        return self.runtime.recall_goal_steering()

    def retry_model_request(self, *, automatic: bool = False) -> None:
        self.runtime.retry_request(automatic=automatic)

    def cancel_model_request(self) -> None:
        self.runtime.cancel_request()

    def start_compaction(self) -> None:
        self.runtime.start_compaction()

    def all_background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        return self.runtime.background_commands(include_output=include_output)

    def running_background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        return self.runtime.running_background_commands(include_output=include_output)

    def get_background_command(
        self, command_id: str, *, include_output: bool = True
    ) -> BackgroundCommandInfo | None:
        return self.runtime.get_background_command(command_id, include_output=include_output)

    def stop_background_command(
        self, command_id: str, *, by_user: bool = True
    ) -> BackgroundCommandInfo | None:
        return self.runtime.stop_background_command(command_id, by_user=by_user)

    def stop_all_background_commands(self, *, by_user: bool = True) -> int:
        return self.runtime.stop_all_background_commands(by_user=by_user)

    def check_switch_allowed(self, action: str = "switch sessions") -> None:
        if not self.hosted:
            self.runtime.check_switch_allowed(action)

    def request_switch_to_new(
        self,
        *,
        workspace: Path | None = None,
        kind: Any = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        self._usage_override = None
        self._thinking_override = None
        return self.runtime.request_switch_to_new(
            workspace=workspace, kind=kind, on_done=on_done
        )

    def request_switch_to_resumed(
        self,
        target_session_id: str,
        *,
        config: ModelsConfig | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        self._usage_override = None
        self._thinking_override = None
        return self.runtime.request_switch_to_resumed(
            target_session_id, config=config, on_done=on_done
        )

    def list_fork_turns(self) -> tuple[ForkTurnItem, ...]:
        return self.runtime.list_fork_turns()

    def fork_session(self, turn_no: int) -> str:
        return self.runtime.fork_session(turn_no)

    def enter_worktree(
        self, name: str | None = None, *, base_ref: str | None = None
    ) -> EnsuredWorktree:
        return self.runtime.enter_worktree(name, base_ref=base_ref)

    def exit_worktree(self, *, remove: bool = False) -> dict[str, Any]:
        return self.runtime.exit_worktree(remove=remove)

    def request_stop(self) -> None:
        self.runtime.stop()

    def request_exit(self, *, immediate: bool = False) -> None:
        self._exit_pending = True
        if self.hosted:
            self._exit_chat()
            return
        if self.turn_running:
            self.runtime.stop_for_exit()
        if immediate or not self.turn_running:
            self.runtime.stop_all_background_commands(by_user=False)
            self._exit_chat()

    async def shutdown(self) -> None:
        self._exit_pending = True
        if self.hosted:
            self.runtime.on_notify = None
        self._unsubscribe()
        await self.runtime.close()

    # ---- runtime event adapter -----------------------------------------------------

    def _on_runtime_event(self, event: RuntimeEvent) -> Any:
        result = self._present_runtime_event(event)
        if self._local_notifications and self._local_notifications.observe(
            event, goal_running=self.goal_running
        ):
            self._notify(event)
        return result

    def _present_runtime_event(self, event: RuntimeEvent) -> Any:
        if isinstance(event, TurnStarted):
            if self._turn_started_at is None:
                self._turn_started_at = monotonic()
            self._begin_transcript()
            if event.source == "background" and event.background_delivery is not None:
                show_bg = getattr(self._presentation, "show_background_completed", None)
                if callable(show_bg):
                    show_bg(event.background_delivery)
            else:
                self._presentation.begin_turn(event.user_text)
        elif isinstance(event, SessionSwitched):
            self._sync_turn_started_at()
        elif isinstance(event, SteersSettled):
            self._presentation.settle_steers()
        elif isinstance(event, TurnEventObserved):
            return self._present_turn_event(event.event, task_settled=event.task_settled)
        elif isinstance(event, TurnCommitted):
            self._attach_transcript_save(event)
        elif isinstance(event, TurnPersistenceFailed):
            self._post_error_line(
                f"session persist failed [{event.code}]: {event.message}", event.error
            )
        elif isinstance(event, TurnEnded):
            try:
                if (
                    event.run_id == 0
                    and event.task_settled
                    and self._turn_started_at is not None
                ):
                    self._show_total_time()
                self._presentation.finish_turn()
            finally:
                if self._transcript is not None:
                    self._transcript.end_capture(sync=True)
        elif isinstance(event, BackgroundCompleted):
            show_bg = getattr(self._presentation, "show_background_completed", None)
            if callable(show_bg):
                show_bg(event.delivery)
        elif isinstance(event, GoalEventObserved):
            return self._present_goal_event(event.event)
        elif isinstance(event, InteractionRequested):
            if self.on_interaction is not None:
                self.on_interaction(event.request)
        elif isinstance(event, WorktreeChanged):
            if self.on_worktree_changed is not None:
                self.on_worktree_changed(event)
            self._changed()
        elif isinstance(event, RuntimeNote):
            if event.level == "error":
                self._post_error_line(event.message, event.error)
            else:
                post = getattr(self._presentation, "post_line", None)
                if callable(post):
                    post(event.message, "note")
        elif isinstance(event, StateChanged):
            self._changed()
            if self._exit_pending and not event.snapshot.turn_running:
                self._exit_chat()
        return None

    def _notify(self, event: RuntimeEvent) -> None:
        if isinstance(event, TurnEnded):
            notify_chat_turn(event.outcome, error=event.error, reply=event.reply)
        elif isinstance(event, GoalEventObserved) and isinstance(event.event, GoalStateChanged):
            snapshot = event.event.snapshot
            notify_chat_goal(snapshot.status, objective=snapshot.objective)

    async def _present_turn_event(
        self, event: TurnEvent, *, task_settled: bool = True
    ) -> None:
        await self._presentation.show_event(event)
        if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)) and task_settled:
            # TurnCommitted saves the transcript before TurnEnded arrives.
            self._show_total_time()

    def _show_total_time(self) -> None:
        started, self._turn_started_at = self._turn_started_at, None
        if started is not None:
            show = getattr(self._presentation, "show_total_time", None)
            if callable(show):
                show(monotonic() - started)

    def _begin_transcript(self, *, new_worker: bool = False) -> None:
        if self._transcript is not None:
            self._transcript.begin_capture(new_worker=new_worker)

    def _attach_transcript_save(self, event: TurnCommitted) -> None:
        if self._transcript is None or event.recovered or event.save_transcript is None:
            return
        if self.goal_running or event.source == "goal":
            capture = self._transcript.active_capture
        else:
            capture = self._transcript.end_capture()
        if capture is None:
            return
        event.save_transcript(capture.render())
        capture.save = event.save_transcript

    def _goal_hook(self, name: str, *args: Any) -> None:
        hook = getattr(self._presentation, name, None)
        if callable(hook):
            hook(*args)

    def _present_goal_event(self, event: GoalEvent) -> Any:
        if isinstance(event, GoalStarted):
            self._begin_transcript()
            self._goal_hook("goal_started", event.snapshot)
        elif isinstance(event, GoalRoundStarted):
            # A Goal round includes background continuations, checks and review.
            replaying = bool(getattr(self.runtime, "replaying", False))
            if not (replaying and self._turn_started_at is not None):
                self._show_total_time()
                self._turn_started_at = monotonic()
            self._begin_transcript(new_worker=True)
            self._goal_hook("goal_round_started", event.round_no, event.max_rounds, event.steering)
        elif isinstance(event, GoalWorkerEvent):
            self._begin_transcript(new_worker=True)
            return self._presentation.show_event(event.event)
        elif isinstance(event, GoalCheckStarted):
            self._goal_hook(
                "goal_check_started", event.round_no, event.index, event.total, event.command
            )
        elif isinstance(event, GoalCheckFinished):
            self._goal_hook("goal_check_result", event.index, event.total, event.outcome)
        elif isinstance(event, GoalReviewStarted):
            self._goal_hook("goal_review_started", event.round_no, event.model_id)
        elif isinstance(event, GoalReviewFinished):
            self._goal_hook("goal_review_verdict", event.round_no, event.verdict)
        elif isinstance(event, GoalStateChanged):
            if event.snapshot.status in ("paused", "achieved", "failed"):
                self._show_total_time()
                self._goal_hook("goal_terminal", event.snapshot)
        return None

    def _post_error_line(self, text: str, err: SnowError | None) -> None:
        post = getattr(self._presentation, "post_line", None)
        if not callable(post):
            return
        steps = " ".join(err.next_steps or ()) if err is not None else ""
        message = f"{text}  next: {steps}" if steps else text
        post(message, "error")
