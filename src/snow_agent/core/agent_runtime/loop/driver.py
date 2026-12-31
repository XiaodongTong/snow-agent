"""Cross-turn scheduling, turn driving, compaction and event-state transitions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...agent_background import (
    BackgroundDelivery,
    BackgroundNotification,
    SubagentNotification,
    format_background_notification,
)
from ...agent_capability_tools import AgentTools
from ...agent_events import (
    BackgroundNotificationDelivered,
    ModelRecoveryWait,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from ...agent_models import read_api_key
from ...agent_shell import RunBashLimits
from ...errors import SnowError
from ...logutil import log_event
from ..context import (
    ActivityState,
    EventHub,
    GoalState,
    InputState,
    SessionBinding,
    TaskAccumulator,
    TurnView,
)
from ..events import (
    BackgroundCompleted,
    RuntimeNote,
    SteersSettled,
    TurnCommitted,
    TurnEnded,
    TurnEventObserved,
    TurnPersistenceFailed,
    TurnStarted,
)
from ..session.assembly import make_session_info
from ..state import ActivityPhase
from .single_turn import (
    TurnInput,
    TurnOutcomeSlot,
    files_payload,
    stream_single_turn,
)


class TurnLoop:
    """Idle-boundary pump, turn driver and event-state transitions for one runtime."""

    def __init__(
        self,
        *,
        oneshot: bool,
        binding: SessionBinding,
        activity: ActivityState,
        inputs: InputState,
        view: TurnView,
        goal: GoalState,
        task: TaskAccumulator,
        events: EventHub,
        emit_state: Callable[[], None],
        retry_pending: Callable[[], None],
        save_transcript: Callable[..., bool],
    ) -> None:
        self.oneshot = oneshot
        self.binding = binding
        self.activity = activity
        self.inputs = inputs
        self.view = view
        self.goal = goal
        self.task = task
        self.events = events
        self.emit_state = emit_state
        self.retry_pending = retry_pending
        self.save_transcript = save_transcript

    def schedule_pump(self) -> None:
        """Schedule one idle-boundary check on the next event-loop turn."""
        if self.activity.closed or self.activity.closing or self.activity.pump_scheduled:
            return
        try:
            loop = self.activity.ensure_loop()
        except RuntimeError:
            return
        self.activity.pump_scheduled = True
        gen = self.activity.generation

        def _run() -> None:
            self.activity.pump_scheduled = False
            if gen != self.activity.generation or self.activity.closed or self.activity.closing:
                return
            self.pump()
            self.activity.wake()

        loop.call_soon(_run)

    def pump(self) -> None:
        """Pick at most one next work item (steer, earliest queue/bg) on an idle boundary."""
        if (
            self.activity.closed
            or self.activity.closing
            or self.activity.phase != "idle"
            or self.activity.deadline_reached
            or self.activity.active_run is not None
        ):
            self.emit_state()
            return
        if self.binding.pending_request is not None:
            if not self.inputs.inbox_paused and self.inputs.inbox.has_steers:
                try:
                    self.retry_pending()
                except SnowError as err:
                    self.events.emit_sync(
                        RuntimeNote(self.binding.session_id, err.message, level="error", error=err)
                    )
            self.emit_state()
            return

        mgr = self.binding.background_manager()
        goal_paused = self.goal.machine is not None and self.goal.machine.status == "paused"
        user_ready = (not self.inputs.inbox_paused) and self.inputs.inbox.has_pending
        bg_ready = (
            (not goal_paused)
            and (not self.inputs.notifications_paused)
            and mgr is not None
            and mgr.has_pending_deliveries
        )
        if not user_ready and not bg_ready:
            self.emit_state()
            return

        pick_bg = False
        if bg_ready and not user_ready:
            pick_bg = True
        elif bg_ready and user_ready and not self.inputs.inbox.has_steers:
            next_bg = mgr.peek_next_delivery() if mgr is not None else None
            next_queue = (
                self.inputs.inbox.pending_queues[0] if self.inputs.inbox.pending_queues else None
            )
            if next_bg is not None and next_queue is not None and next_bg.seq < next_queue.id:
                pick_bg = True

        if pick_bg and mgr is not None:
            notif = mgr.pop_next_delivery()
            if notif is None:
                self.emit_state()
                return
            notif_text = format_background_notification(notif)
            self.launch(
                TurnInput(
                    user_text=notif_text,
                    model_text=notif_text,
                    initial_notifications=(notif,),
                    resume=False,
                    owner="turn",
                    source="background",
                )
            )
            return

        item = self.inputs.inbox.pop_next_turn()
        if item is None:
            self.emit_state()
            return
        self.launch(
            TurnInput(
                user_text=item.text,
                model_text=item.model_text(),
                initial_notifications=(),
                resume=False,
                owner="turn",
                source="user",
            )
        )

    def start_turn(self, turn: TurnInput) -> None:
        start = getattr(self.binding.persistence, "start_turn", None)
        if not turn.resume and start is not None:
            start(turn.user_text, turn.model_text, self.binding.mode, turn.owner)

    def task_continuing(self) -> bool:
        """Whether active or queued subagents are still holding this task open."""
        if self.inputs.notifications_paused or self.goal.running:
            return False
        return self.binding.waiting_for_subagents(notifications_paused=False)

    def launch(self, turn: TurnInput) -> None:
        """Acquire the run slot, emit ``TurnStarted``, and spawn the turn driver task."""
        self.start_turn(turn)
        phase: ActivityPhase = "background_turn" if turn.source == "background" else "turn"
        preserve_timer = self.activity.turn_started_at is not None
        run_id = self.activity.begin(phase, self.view, preserve_timer=preserve_timer)
        gen = self.activity.generation
        self.events.emit_sync(
            TurnStarted(
                session_id=self.binding.session_id,
                run_id=run_id,
                user_text=turn.user_text,
                source=turn.source,
                background_delivery=(
                    turn.initial_notifications[0] if turn.initial_notifications else None
                ),
            )
        )
        self.emit_state()
        self.activity.launch_task(self.drive(run_id, gen, turn))

    async def drive(self, run_id: int, generation: int, turn: TurnInput) -> None:
        """Drive one turn to completion, commit once, emit ``TurnEnded``, and release the slot."""
        slot = TurnOutcomeSlot()
        keep_timer = False
        # Goal workers use their own driver. Chat, side questions and Buddy keep
        # their existing background lifetimes.
        tools = self.binding.tools if self.oneshot else None
        if isinstance(tools, AgentTools):
            tools.workspace.set_run_limits(RunBashLimits.from_env())
            tools.run_commands = ()
        try:
            if self.activity.deadline_reached:
                return
            async for event, pause_on_error in stream_single_turn(
                session=self.binding.session,
                entry=self.binding.entry,
                thinking=self.binding.thinking,
                persistence=self.binding.persistence,
                turn=turn,
                is_active=lambda: self.activity.is_active(run_id, generation),
                is_stopping=lambda: self.activity.stopping,
                has_pending_inbox=lambda: bool(self.inputs.inbox),
                requeue_unclaimed=self.requeue_unclaimed,
                on_committed=lambda stored, fin: self.on_committed(
                    run_id, generation, turn, stored, fin
                ),
                on_persist_failed=lambda err: self.on_persist_failed(run_id, err),
                outcome_slot=slot,
            ):
                if not self.activity.is_active(run_id, generation):
                    return
                await self.apply_and_emit_event(run_id, event, pause_on_error=pause_on_error)
            res = slot.result
            if res is not None and self.activity.is_active(run_id, generation):
                self.task.record(res)
                if (
                    isinstance(tools, AgentTools)
                    and res.outcome == "finished"
                    and not res.persist_error
                ):
                    for command in tools.background.running_commands():
                        log_event("agent_bg_wait", command_id=command.command_id, pid=command.pid)
                settled = res.outcome == "cancelled" or not self.task_continuing()
                keep_timer = not settled
                await self.events.emit(
                    TurnEnded(
                        session_id=self.binding.session_id,
                        run_id=run_id,
                        outcome=res.outcome,
                        source=turn.source,
                        error=res.error or res.persist_error,
                        reply=res.reply if res.outcome == "finished" else "",
                        task_settled=settled,
                    )
                )
        finally:
            if isinstance(tools, AgentTools):
                tools.workspace.set_run_limits(None)
                tools.run_commands = None
            self.finish(run_id, generation, keep_timer=keep_timer)

    async def compact(self, run_id: int, generation: int) -> None:
        """Run manual context compaction under the active run slot."""
        session = self.binding.session

        def _save(checkpoint: Any) -> None:
            if (
                not self.activity.is_active(run_id, generation)
                or session is not self.binding.session
                or self.activity.closing
                or self.activity.closed
            ):
                raise SnowError("session_changed", "Compaction cancelled.")
            if self.binding.persistence is not None:
                self.binding.persistence.save_checkpoint(session, checkpoint)

        try:
            if not self.activity.is_active(run_id, generation) or self.activity.stopping:
                return
            async for event in session.compact(
                lambda: read_api_key(self.binding.entry), save=_save
            ):
                if not self.activity.is_active(run_id, generation):
                    return
                await self.apply_and_emit_event(run_id, event, pause_on_error=True)
        except SnowError as err:
            if self.activity.is_active(run_id, generation):
                await self.events.emit(
                    RuntimeNote(
                        self.binding.session_id,
                        f"Compaction failed [{err.code}]: {err.message}",
                        level="error",
                        error=err,
                    )
                )
        except Exception:  # noqa: BLE001
            if self.activity.is_active(run_id, generation):
                await self.events.emit(
                    RuntimeNote(
                        self.binding.session_id, "Context compaction failed.", level="error"
                    )
                )
        finally:
            if self.activity.is_active(run_id, generation):
                self.refresh_usage_snapshot()
                await self.events.emit(
                    TurnEnded(
                        session_id=self.binding.session_id,
                        run_id=run_id,
                        outcome="finished",
                        source="user",
                    )
                )
            self.finish(run_id, generation)

    async def apply_event(self, run_id: int, event: TurnEvent, *, pause_on_error: bool) -> None:
        """Apply runtime state updates for one turn event before notifying observers."""
        model = self.binding.entry.id
        settled = self.view.awaiting_steered_reply and (
            isinstance(event, (ToolCallStarted, TurnFinished))
            or (isinstance(event, (ThinkingDelta, TextDelta)) and bool(event.text.strip()))
        )
        if settled:
            self.view.awaiting_steered_reply = False
            await self.events.emit(SteersSettled(self.binding.session_id, run_id))

        # Only deltas continue a stream. Tool, retry, steer and turn boundaries
        # all return the activity indicator to its ordinary running state.
        if isinstance(event, TextDelta):
            self.view.partial_answer = (self.view.partial_answer + event.text)[-2048:]
        elif isinstance(
            event, (ToolCallStarted, TransportRetry, SteerInjected, TurnCancelled,
                    TurnFailed, TurnFinished)
        ):
            self.view.partial_answer = ""
        previous = self.view.stream_kind
        if isinstance(event, ThinkingDelta):
            if event.text.strip():
                self.view.stream_kind = "thinking"
        elif isinstance(event, TextDelta):
            self.view.stream_kind = "text"
        else:
            self.view.stream_kind = None
        changed = settled or self.view.stream_kind != previous
        outcome: str | None = None
        if isinstance(event, ModelRecoveryWait):
            self.view.model_wait = event.recovery
            changed = True
        elif isinstance(event, UsageUpdated):
            self.view.usage_snapshot = event.snapshot
            changed = True
        elif isinstance(event, ToolCallStarted):
            self.view.tools_running[event.call_id] = event.name
            changed = True
        elif isinstance(event, ToolCallFinished):
            self.view.tools_running.pop(event.call_id, None)
            changed = True
        elif isinstance(event, SteerInjected):
            self.view.awaiting_steered_reply = True
            log_event("agent_steer_injected", model=model, count=len(event.items))
            changed = True
        elif isinstance(event, BackgroundNotificationDelivered):
            log_event("agent_bg_delivered", model=model, count=len(event.notifications))
            changed = True
        elif isinstance(event, TurnFinished):
            outcome = "finished"
            self.view.last_outcome = ""
        elif isinstance(event, TurnFailed):
            outcome = self.view.last_outcome = "failed"
            self.inputs.inbox_paused |= pause_on_error
        elif isinstance(event, TurnCancelled):
            outcome = self.view.last_outcome = "cancelled"

        if isinstance(event, (TurnFailed, TurnCancelled)) and event.rolled_back_notifications:
            self.inputs.notifications_paused = True
        if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)) and event.usage is not None:
            self.view.usage_snapshot = event.usage
            changed = True

        if changed:
            self.emit_state()

        if isinstance(event, (TurnFailed, TurnCancelled)):
            extra = {"code": event.code} if isinstance(event, TurnFailed) else {}
            log_event(
                "agent_turn_end",
                model=model,
                outcome=outcome,
                rolled_back_steers=len(event.rolled_back_steers) or None,
                **extra,
            )
        elif outcome is not None:
            log_event("agent_turn_end", model=model, outcome=outcome)

    async def apply_and_emit_event(
        self, run_id: int, event: TurnEvent, *, pause_on_error: bool
    ) -> None:
        await self.apply_event(run_id, event, pause_on_error=pause_on_error)
        settled = True
        if isinstance(event, (TurnFinished, TurnFailed)):
            settled = not self.task_continuing()
        await self.events.emit(
            TurnEventObserved(
                self.binding.session_id,
                run_id,
                event,
                self.binding.entry.id,
                task_settled=settled,
            )
        )

    async def on_committed(
        self,
        run_id: int,
        generation: int,
        turn: TurnInput,
        stored: dict[str, Any],
        finished: TurnFinished,
    ) -> None:
        sid = str(stored["session_id"])
        turn_no = int(stored["turn_no"])
        self.binding.info = make_session_info(
            session=self.binding.session,
            persistence=self.binding.persistence,
            cwd=self.binding.cwd,
            entry=self.binding.entry,
            thinking=self.binding.thinking,
            resumed=self.binding.info.resumed,
            turns=self.binding.info.turns,
            total_turns=int(stored.get("turn_count", turn_no)),
            model_fallback_from=self.binding.info.model_fallback_from,
            notes=self.binding.info.notes,
        )

        def _save_transcript(rendered: str) -> None:
            self.save_transcript(sid, turn_no, rendered, generation=generation)

        await self.events.emit(
            TurnCommitted(
                session_id=sid,
                run_id=run_id,
                turn_no=turn_no,
                user_text=turn.user_text,
                reply=finished.reply,
                files=files_payload(finished.files),
                recovered=turn.resume,
                source=turn.source,
                save_transcript=_save_transcript,
            )
        )

    async def on_persist_failed(self, run_id: int, err: SnowError) -> None:
        await self.events.emit(
            TurnPersistenceFailed(
                session_id=self.binding.session_id,
                run_id=run_id,
                code=err.code,
                message=err.message,
                next_steps=tuple(err.next_steps or ()),
                error=err,
            )
        )

    def finish(self, run_id: int, generation: int, *, keep_timer: bool = False) -> None:
        if not self.activity.release(run_id, generation, keep_timer=keep_timer):
            return
        self.view.stream_kind = None
        self.view.tools_running.clear()
        self.view.awaiting_steered_reply = False
        self.view.model_wait = None
        if (
            not self.activity.closed
            and not self.activity.closing
            and self.activity.phase != "switching"
        ):
            self.activity.phase = "idle"
        self.emit_state()
        if not self.activity.closed and not self.activity.closing:
            self.schedule_pump()

    def settle_stopped_subagents(self) -> None:
        """Complete an idle ``ctrl+c`` stop once all cancelled subagents have settled."""
        if (
            not self.activity.stopping
            or self.activity.turn_running
            or self.binding.has_running_subagents
            or bool(self.binding.running_subagents())
        ):
            return
        self.activity.stopping = False
        had_timer = self.activity.turn_started_at is not None
        self.activity.clear_timer()
        self.view.last_outcome = "cancelled"
        if had_timer:
            self.events.emit_sync(
                TurnEnded(
                    session_id=self.binding.session_id,
                    run_id=0,
                    outcome="cancelled",
                    source="background",
                    task_settled=True,
                )
            )
        self.emit_state()

    def handle_background_event(self, generation: int, kind: str, payload: Any) -> None:
        if (
            self.activity.closed
            or self.activity.closing
            or generation != self.activity.generation
        ):
            return
        if kind == "completed" and isinstance(
            payload, (BackgroundNotification, SubagentNotification)
        ):
            if isinstance(payload, BackgroundNotification) and not self.inputs.inbox_paused:
                self.inputs.notifications_paused = False
            if (
                self.activity.phase == "idle"
                and self.activity.active_run is None
                and not self.inputs.notifications_paused
            ):
                self.events.emit_sync(BackgroundCompleted(self.binding.session_id, payload))
                self.pump()
            elif isinstance(payload, SubagentNotification) and payload.status == "cancelled":
                self.events.emit_sync(BackgroundCompleted(self.binding.session_id, payload))
                if self.activity.stopping and not self.activity.turn_running:
                    self.settle_stopped_subagents()
                else:
                    self.emit_state()
            else:
                self.emit_state()
            return
        self.emit_state()

    def requeue_unclaimed(self, notifications: tuple[BackgroundDelivery, ...]) -> None:
        mgr = self.binding.background_manager()
        if mgr is not None and notifications:
            tok = object()
            mgr.claim_deliveries(tok, notifications)
            mgr.requeue_deliveries(tok)
        self.inputs.notifications_paused = True

    def refresh_usage_snapshot(self) -> None:
        snapshot = getattr(self.binding.session, "usage_snapshot", None)
        if snapshot is not None:
            self.view.usage_snapshot = snapshot


__all__ = [
    "TurnLoop",
]
