"""Cross-turn scheduling, turn driving, compaction and event-state transitions."""

from __future__ import annotations

from typing import Any

from ..agent_background import format_background_notification
from ..agent_events import (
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
from ..agent_models import read_api_key
from ..errors import SnowError
from ..logutil import log_event
from .assembly import make_session_info
from .events import (
    RuntimeNote,
    SteersSettled,
    TurnCommitted,
    TurnEnded,
    TurnEventObserved,
    TurnPersistenceFailed,
    TurnStarted,
)
from .state import ActivityPhase
from .turn_runner import (
    TurnExecutionResult,
    TurnInput,
    TurnOutcomeSlot,
    files_payload,
    merge_file_entries,
    stream_single_turn,
)


def schedule_pump(rt: Any) -> None:
    """Schedule one idle-boundary check on the next event-loop turn."""
    if rt._closed or rt._closing or rt._pump_scheduled:
        return
    try:
        loop = rt._ensure_loop()
    except RuntimeError:
        return
    rt._pump_scheduled = True
    gen = rt._generation

    def _run() -> None:
        rt._pump_scheduled = False
        if gen != rt._generation or rt._closed or rt._closing:
            return
        pump_next(rt)
        rt._wake()

    loop.call_soon(_run)


def pump_next(rt: Any) -> None:
    """Pick at most one next work item (steer, earliest queue/bg) on an idle boundary."""
    if rt._closed or rt._closing or rt._phase != "idle" or rt._active_run is not None:
        rt._emit_state()
        return
    if rt.pending_request is not None:
        if not rt._inbox_paused and rt._inbox.has_steers:
            try:
                rt.retry_request()
            except SnowError as err:
                rt._emit_sync(RuntimeNote(rt.session_id, err.message, level="error", error=err))
        rt._emit_state()
        return

    mgr = rt._background_manager()
    goal_paused = rt._goal is not None and rt._goal.status == "paused"
    user_ready = (not rt._inbox_paused) and rt._inbox.has_pending
    bg_ready = (
        (not goal_paused)
        and (not rt._notifications_paused)
        and mgr is not None
        and mgr.has_pending_deliveries
    )
    if not user_ready and not bg_ready:
        rt._emit_state()
        return

    pick_bg = False
    if bg_ready and not user_ready:
        pick_bg = True
    elif bg_ready and user_ready and not rt._inbox.has_steers:
        next_bg = mgr.peek_next_delivery() if mgr is not None else None
        next_queue = rt._inbox.pending_queues[0] if rt._inbox.pending_queues else None
        if next_bg is not None and next_queue is not None and next_bg.seq < next_queue.id:
            pick_bg = True

    if pick_bg and mgr is not None:
        notif = mgr.pop_next_delivery()
        if notif is None:
            rt._emit_state()
            return
        notif_text = format_background_notification(notif)
        launch_turn(
            rt,
            TurnInput(
                user_text=notif_text,
                model_text=notif_text,
                initial_notifications=(notif,),
                resume=False,
                owner="turn",
                source="background",
            ),
        )
        return

    item = rt._inbox.pop_next_turn()
    if item is None:
        rt._emit_state()
        return
    launch_turn(
        rt,
        TurnInput(
            user_text=item.text,
            model_text=item.model_text(),
            initial_notifications=(),
            resume=False,
            owner="turn",
            source="user",
        ),
    )


def launch_turn(rt: Any, turn: TurnInput) -> None:
    """Acquire the run slot, emit ``TurnStarted``, and spawn the turn driver task."""
    phase: ActivityPhase = "background_turn" if turn.source == "background" else "turn"
    run_id = rt._begin_run(phase, emit_state=False)
    gen = rt._generation
    rt._emit_sync(
        TurnStarted(
            session_id=rt.session_id,
            run_id=run_id,
            user_text=turn.user_text,
            source=turn.source,
            background_delivery=(
                turn.initial_notifications[0] if turn.initial_notifications else None
            ),
        )
    )
    rt._emit_state()
    rt._launch_task(drive_turn(rt, run_id, gen, turn))


async def drive_turn(rt: Any, run_id: int, generation: int, turn: TurnInput) -> None:
    """Drive one turn to completion, commit once, emit ``TurnEnded``, and release the slot."""
    slot = TurnOutcomeSlot()
    try:
        async for event, pause_on_error in stream_single_turn(
            session=rt._session,
            entry=rt._entry,
            thinking=rt._thinking,
            persistence=rt._persistence,
            turn=turn,
            is_active=lambda: rt._is_run_active(run_id, generation),
            is_stopping=lambda: rt._stopping,
            has_pending_inbox=lambda: bool(rt._inbox),
            requeue_unclaimed=rt._requeue_unclaimed,
            on_committed=lambda stored, fin: on_turn_committed(
                rt, run_id, generation, turn, stored, fin
            ),
            on_persist_failed=lambda err: on_persist_failed(rt, run_id, err),
            outcome_slot=slot,
        ):
            if not rt._is_run_active(run_id, generation):
                return
            await apply_and_emit_turn_event(rt, run_id, event, pause_on_error=pause_on_error)
        res = slot.result
        if res is not None and rt._is_run_active(run_id, generation):
            record_turn_result(rt, res)
            await rt._emit(
                TurnEnded(
                    session_id=rt.session_id,
                    run_id=run_id,
                    outcome=res.outcome,
                    source=turn.source,
                    error=res.error or res.persist_error,
                )
            )
    finally:
        finish_run(rt, run_id, generation)


async def run_compaction(rt: Any, run_id: int, generation: int) -> None:
    """Run manual context compaction under the active run slot."""
    session = rt._session

    def _save(checkpoint: Any) -> None:
        if (
            not rt._is_run_active(run_id, generation)
            or session is not rt._session
            or rt._closing
            or rt._closed
        ):
            raise SnowError("session_changed", "Compaction cancelled.")
        if rt._persistence is not None:
            rt._persistence.save_checkpoint(session, checkpoint)

    try:
        if not rt._is_run_active(run_id, generation) or rt._stopping:
            return
        async for event in session.compact(lambda: read_api_key(rt._entry), save=_save):
            if not rt._is_run_active(run_id, generation):
                return
            await apply_and_emit_turn_event(rt, run_id, event, pause_on_error=True)
    except SnowError as err:
        if rt._is_run_active(run_id, generation):
            await rt._emit(
                RuntimeNote(
                    rt.session_id,
                    f"Compaction failed [{err.code}]: {err.message}",
                    level="error",
                    error=err,
                )
            )
    except Exception:  # noqa: BLE001
        if rt._is_run_active(run_id, generation):
            await rt._emit(
                RuntimeNote(rt.session_id, "Context compaction failed.", level="error")
            )
    finally:
        if rt._is_run_active(run_id, generation):
            rt._refresh_usage_snapshot()
            await rt._emit(
                TurnEnded(
                    session_id=rt.session_id,
                    run_id=run_id,
                    outcome="finished",
                    source="user",
                )
            )
        finish_run(rt, run_id, generation)


async def apply_turn_event_state(
    rt: Any, run_id: int, event: TurnEvent, *, pause_on_error: bool
) -> None:
    """Apply runtime state updates for one turn event before notifying observers."""
    model = rt._entry.id
    settled = rt._awaiting_steered_reply and (
        isinstance(event, (ToolCallStarted, TurnFinished))
        or (isinstance(event, (ThinkingDelta, TextDelta)) and bool(event.text.strip()))
    )
    if settled:
        rt._awaiting_steered_reply = False
        await rt._emit(SteersSettled(rt.session_id, run_id))

    changed = settled
    outcome: str | None = None
    if isinstance(event, (ThinkingDelta, TextDelta)):
        streaming = isinstance(event, TextDelta)
        if rt._streaming_text != streaming:
            rt._streaming_text = streaming
            changed = True
    elif isinstance(event, ModelRecoveryWait):
        rt._model_wait = event.recovery
        changed = True
    elif isinstance(event, UsageUpdated):
        rt._usage_snapshot = event.snapshot
        changed = True
    elif isinstance(event, ToolCallStarted):
        rt._tools_running[event.call_id] = event.name
        changed = True
    elif isinstance(event, ToolCallFinished):
        rt._tools_running.pop(event.call_id, None)
        rt._streaming_text = False
        changed = True
    elif isinstance(event, SteerInjected):
        rt._streaming_text = False
        rt._awaiting_steered_reply = True
        log_event("agent_steer_injected", model=model, count=len(event.items))
        changed = True
    elif isinstance(event, BackgroundNotificationDelivered):
        log_event("agent_bg_delivered", model=model, count=len(event.notifications))
        changed = True
    elif isinstance(event, TurnFinished):
        outcome = "finished"
        rt._last_outcome = ""
    elif isinstance(event, TurnFailed):
        outcome = rt._last_outcome = "failed"
        rt._inbox_paused |= pause_on_error
    elif isinstance(event, TurnCancelled):
        outcome = rt._last_outcome = "cancelled"

    if isinstance(event, (TurnFailed, TurnCancelled)) and event.rolled_back_notifications:
        rt._notifications_paused = True
    if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)) and event.usage is not None:
        rt._usage_snapshot = event.usage
        changed = True

    if changed:
        rt._emit_state()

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


async def apply_and_emit_turn_event(
    rt: Any, run_id: int, event: TurnEvent, *, pause_on_error: bool
) -> None:
    await apply_turn_event_state(rt, run_id, event, pause_on_error=pause_on_error)
    await rt._emit(TurnEventObserved(rt.session_id, run_id, event, rt._entry.id))


async def on_turn_committed(
    rt: Any,
    run_id: int,
    generation: int,
    turn: TurnInput,
    stored: dict[str, Any],
    finished: TurnFinished,
) -> None:
    sid = str(stored["session_id"])
    turn_no = int(stored["turn_no"])
    rt._info = make_session_info(
        session=rt._session,
        persistence=rt._persistence,
        cwd=rt.cwd,
        entry=rt._entry,
        thinking=rt._thinking,
        resumed=rt._info.resumed,
        turns=rt._info.turns,
        total_turns=int(stored.get("turn_count", turn_no)),
        model_fallback_from=rt._info.model_fallback_from,
        notes=rt._info.notes,
    )

    def _save_transcript(rendered: str) -> None:
        rt.save_turn_transcript(sid, turn_no, rendered, generation=generation)

    await rt._emit(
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


async def on_persist_failed(rt: Any, run_id: int, err: SnowError) -> None:
    await rt._emit(
        TurnPersistenceFailed(
            session_id=rt.session_id,
            run_id=run_id,
            code=err.code,
            message=err.message,
            next_steps=tuple(err.next_steps or ()),
            error=err,
        )
    )


def record_turn_result(rt: Any, result: TurnExecutionResult) -> None:
    merge_file_entries(rt._task_files, result.files)
    if result.outcome == "finished":
        rt._task_reply = result.reply
        if result.persist_error is not None:
            rt._task_persist_error = result.persist_error
    else:
        rt._task_error = result.error


def finish_run(rt: Any, run_id: int, generation: int) -> None:
    if rt._active_run != run_id or generation != rt._generation:
        return
    rt._active_run = None
    rt._active_task = None
    rt._stopping = False
    rt._tools_running.clear()
    rt._awaiting_steered_reply = False
    rt._model_wait = None
    if not rt._closed and not rt._closing and rt._phase != "switching":
        rt._phase = "idle"
    rt._emit_state()
    if not rt._closed and not rt._closing:
        schedule_pump(rt)


__all__ = [
    "apply_and_emit_turn_event",
    "apply_turn_event_state",
    "drive_turn",
    "finish_run",
    "launch_turn",
    "on_persist_failed",
    "on_turn_committed",
    "pump_next",
    "record_turn_result",
    "run_compaction",
    "schedule_pump",
]
