"""Goal runner wiring, execution bridge and non-interactive error mapping."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal

from ..agent_background import BackgroundDelivery
from ..agent_events import TurnEvent
from ..agent_goal import (
    STOP_TURN_FAILED,
    STOP_USER_PAUSED,
    GoalBudget,
    GoalCheckStarted,
    GoalCriteria,
    GoalEvent,
    GoalRoundStarted,
    GoalStateChanged,
    GoalStateMachine,
    GoalWorkerEvent,
    goal_to_public_dict,
)
from ..agent_goal_verify import GoalRunner
from ..agent_models import ModelEntry, ModelsConfig, read_api_key, select_model
from ..errors import SnowError
from .assembly import build_reviewer_session
from .events import GoalEventObserved, RuntimeNote, TurnEnded
from .state import TurnSource
from .turn_runner import (
    TurnInput,
    TurnOutcomeSlot,
    files_payload,
    merge_file_entries,
    stream_single_turn,
)

#: stop_reason -> ``goal_*`` error code for non-interactive hosts.
STOP_ERROR_CODES = {
    "max_rounds_reached": "goal_max_rounds_reached",
    "max_stalls_reached": "goal_max_stalls_reached",
    "max_duration_reached": "goal_max_duration_reached",
    "reviewer_blocked": "goal_reviewer_blocked",
    "reviewer_failed": "goal_reviewer_failed",
    "user_interrupted": "goal_cancelled",
    "user_paused": "goal_cancelled",
    "steering_pending_at_budget": "goal_max_rounds_reached",
}


def budget_next_steps(stop_reason: str | None) -> tuple[str, ...]:
    """Next-step hints for a non-interactive goal guardrail stop."""
    steps = [
        "Continue in the chat: snow-agent agent chat --session <id>"
        " (a new /goal there reuses the conversation)."
    ]
    if stop_reason == "max_rounds_reached":
        steps.append(
            "Re-run with the same session and a higher budget, e.g."
            " snow-agent agent run --goal ... --session <id> --max-rounds 16."
        )
    elif stop_reason == "max_duration_reached":
        steps.append(
            "Re-run with the same session and a higher budget, e.g."
            " snow-agent agent run --goal ... --session <id> --max-duration 1h."
        )
    elif stop_reason == "max_stalls_reached":
        steps.append("Inspect details.goal; stalled rounds repeated the same failure.")
    return tuple(steps)


def resolve_reviewer_factory(
    *,
    criteria: GoalCriteria,
    current_entry: ModelEntry,
    entries: tuple[ModelEntry, ...],
    config_path: Path | None,
    default_model_id: str | None,
    root: Path,
    interactive: bool,
    reviewer_session_factory: Callable[..., Any] | None = None,
) -> Callable[[], tuple[Any, str]] | None:
    """Resolve the isolated reviewer factory for one goal run."""
    if not criteria.reviewer:
        return None
    reviewer_model = criteria.reviewer_model_id
    reviewer_entry = current_entry
    if reviewer_model:
        if interactive:
            def _reject() -> tuple[Any, str]:
                raise SnowError(
                    "invalid_arguments",
                    "/goal does not support a custom reviewer model; use the"
                    " current session model.",
                )

            return _reject
        config = ModelsConfig(
            entries=entries,
            default_id=default_model_id,
            config_path=config_path or Path("models.yaml"),
        )
        reviewer_entry = select_model(config, reviewer_model)

    def _factory() -> tuple[Any, str]:
        return build_reviewer_session(
            reviewer_entry, root, factory=reviewer_session_factory
        )

    return _factory


def start_goal(rt: Any, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
    """Validate and start a new Goal loop on ``rt``."""
    if rt._closed or rt._closing or rt._phase == "switching":
        raise SnowError("invalid_arguments", "Cannot start a goal while closing or switching.")
    if not isinstance(objective, str) or not objective.strip():
        raise SnowError(
            "invalid_arguments",
            "The --goal text is empty.",
            next_steps=("Pass the objective with --goal 'TEXT'.",),
        )
    if rt._goal is not None and rt._goal.status in ("working", "verifying", "paused"):
        raise SnowError(
            "invalid_arguments",
            "A goal is already active; check its status, pause or clear it first.",
            next_steps=("/goal status · /goal pause · /goal clear",),
        )
    if rt.turn_running:
        raise SnowError(
            "turn_in_progress",
            "A turn is running; stop it (ctrl+c) before starting a goal.",
        )
    if rt.pending_request is not None:
        rt._persistence.require_no_pending()
    rt._refuse_goal_in_plan("starting")
    reviewer_factory = resolve_reviewer_factory(
        criteria=criteria,
        current_entry=rt._entry,
        entries=rt._entries,
        config_path=rt._config_path,
        default_model_id=rt._default_model_id,
        root=rt.cwd,
        interactive=rt.capabilities.interactive,
        reviewer_session_factory=rt._reviewer_session_factory,
    )
    machine = GoalStateMachine(objective=objective, criteria=criteria, budget=budget)
    rt._goal = machine
    rt._goal_check_progress = None
    if not rt.capabilities.interactive:
        rt._reset_oneshot_accumulator("goal")
    machine.start()
    launch_goal_run(rt, "round", reviewer_factory=reviewer_factory)


def pause_goal(rt: Any) -> None:
    """Request pausing ``rt``'s running goal."""
    if not rt.goal_running:
        raise SnowError("invalid_arguments", "No running goal to pause.")
    rt._stopping = True
    assert rt._goal_runner is not None
    if rt.pending_request is not None and rt._persistence is not None:
        rt._persistence.preserve_pending_on_cancel = True
    rt._goal_runner.request_pause(STOP_USER_PAUSED)
    rt._emit_state()


def resume_goal(
    rt: Any,
    *,
    max_rounds: int | None = None,
    max_stalls: int | None = None,
    max_duration_seconds: float | None = None,
    steering: tuple[str, ...] = (),
) -> None:
    """Resume ``rt``'s paused goal, optionally extending budgets or adding steering."""
    machine = rt._goal
    if machine is None or machine.status != "paused":
        raise SnowError("invalid_arguments", "No paused goal to resume.")
    if rt.turn_running:
        raise SnowError(
            "turn_in_progress",
            "A manual turn is running; wait for it to finish before resuming.",
        )
    if rt.pending_request is not None and rt._pending_goal_prompt() is None:
        rt._persistence.require_no_pending()
    rt._refuse_goal_in_plan("resuming")
    if steering:
        machine.add_steering(steering)
        machine.intervened_while_paused = True
    mode = machine.resume(
        max_rounds=max_rounds,
        max_stalls=max_stalls,
        max_duration_seconds=max_duration_seconds,
    )
    reviewer_factory = resolve_reviewer_factory(
        criteria=machine.criteria,
        current_entry=rt._entry,
        entries=rt._entries,
        config_path=rt._config_path,
        default_model_id=rt._default_model_id,
        root=rt.cwd,
        interactive=rt.capabilities.interactive,
        reviewer_session_factory=rt._reviewer_session_factory,
    )
    launch_goal_run(rt, mode, reviewer_factory=reviewer_factory)


def clear_goal(rt: Any) -> None:
    """Drop a paused or terminal goal from ``rt``."""
    if rt._goal is None:
        raise SnowError("invalid_arguments", "There is no goal to clear.")
    if rt._goal.status in ("working", "verifying"):
        raise SnowError(
            "invalid_arguments",
            "The goal is still running; pause it (ctrl+c or /goal pause) first.",
        )
    rt._clear_goal_internal()
    rt._emit_state()


def enqueue_goal_steering(rt: Any, text: str) -> None:
    if rt._goal is None or not rt.goal_running:
        raise SnowError("invalid_arguments", "No running goal to steer.")
    rt._goal.add_steering((text,))
    rt._emit_state()


def recall_goal_steering(rt: Any) -> str | None:
    machine = rt._goal
    if machine is None or not machine.pending_steering:
        return None
    text = machine.pending_steering.pop()
    rt._emit_state()
    return text


def launch_goal_run(
    rt: Any,
    mode: str,
    *,
    reviewer_factory: Callable[[], tuple[Any, str]] | None,
) -> None:
    """Create a :class:`GoalRunner` wired to ``rt`` and launch its driver task."""
    machine = rt._goal
    assert machine is not None
    try:
        api_key = read_api_key(rt._entry)
    except SnowError as err:
        if not rt.capabilities.interactive:
            rt._goal = None
            raise
        machine.pause(STOP_TURN_FAILED)
        rt._emit_sync(
            RuntimeNote(
                rt.session_id,
                f"goal stopped [{err.code}]: {err.message}",
                level="error",
                error=err,
            )
        )
        rt._emit_state()
        return

    rt._inbox_paused = False
    run_id = rt._begin_run("goal_working")
    gen = rt._generation
    runner_holder: list[GoalRunner] = []

    def _worker_turn(
        prompt: str,
        key: str,
        *,
        initial_notifications: tuple[BackgroundDelivery, ...] = (),
    ) -> AsyncIterator[TurnEvent]:
        return _stream_goal_worker_turn(
            rt, run_id, gen, prompt, key, initial_notifications=initial_notifications
        )

    def _pop_for_goal() -> BackgroundDelivery | None:
        if not runner_holder or rt._goal_runner is not runner_holder[0]:
            return None
        mgr = rt._background_manager()
        return mgr.pop_next_delivery() if mgr is not None else None

    async def _wait_for_goal(
        *, cancel_event: asyncio.Event | None = None, timeout: float | None = None
    ) -> bool:
        mgr = rt._background_manager()
        if mgr is None:
            return False
        return bool(await mgr.wait_for_change(cancel_event=cancel_event, timeout=timeout))

    runner = GoalRunner(
        machine=machine,
        worker_session=rt._session,
        worker_api_key=api_key,
        workspace_root=rt.cwd,
        reviewer_factory=reviewer_factory,
        persist_turn=None,
        worker_turn=_worker_turn,
        pending_prompt=rt._pending_goal_prompt,
        pop_background_delivery=_pop_for_goal,
        wait_background_change=_wait_for_goal,
        has_background_work=rt._has_background_work,
        has_pending_background=rt._has_pending_background,
    )
    runner_holder.append(runner)
    rt._goal_runner = runner
    rt._last_goal_runner = runner
    rt._launch_task(_drive_goal(rt, run_id, gen, runner, mode))


async def _stream_goal_worker_turn(
    rt: Any,
    run_id: int,
    generation: int,
    prompt: str,
    api_key: str,
    *,
    initial_notifications: tuple[BackgroundDelivery, ...] = (),
) -> AsyncIterator[TurnEvent]:
    pending = rt.pending_request
    resume = pending is not None and not initial_notifications
    source: TurnSource = "background" if initial_notifications else "goal"
    turn = TurnInput(
        user_text=prompt,
        model_text=prompt,
        initial_notifications=initial_notifications,
        resume=resume,
        owner="goal",
        source=source,
    )
    slot = TurnOutcomeSlot()
    async for event, _pause in stream_single_turn(
        session=rt._session,
        entry=rt._entry,
        thinking=rt._thinking,
        persistence=rt._persistence,
        turn=turn,
        is_active=lambda: rt._is_run_active(run_id, generation),
        is_stopping=lambda: False,
        has_pending_inbox=lambda: False,
        requeue_unclaimed=rt._requeue_unclaimed,
        on_committed=lambda stored, fin: rt._on_turn_committed(
            run_id, generation, turn, stored, fin
        ),
        on_persist_failed=lambda err: rt._on_persist_failed(run_id, err),
        outcome_slot=slot,
        api_key_override=api_key,
    ):
        yield event
    if slot.result is not None and slot.result.outcome == "finished":
        rt._task_reply = slot.result.reply
        merge_file_entries(rt._task_files, slot.result.files)
        if slot.result.persist_error is not None:
            rt._task_persist_error = slot.result.persist_error


async def _drive_goal(
    rt: Any, run_id: int, generation: int, runner: GoalRunner, mode: str
) -> None:
    try:
        async for event in runner.run(mode):
            if not rt._is_run_active(run_id, generation):
                return
            await _handle_goal_event(rt, run_id, event)
    except Exception:  # noqa: BLE001 - runtime survives broken goal run cleanly
        if rt._is_run_active(run_id, generation):
            machine = rt._goal
            if machine is not None and machine.status in ("working", "verifying"):
                machine.pause(STOP_TURN_FAILED)
            await rt._emit(
                RuntimeNote(
                    rt.session_id,
                    "goal failed unexpectedly; it is paused (/goal resume retries).",
                    level="error",
                )
            )
            if machine is not None:
                await rt._emit(
                    GoalEventObserved(
                        rt.session_id, run_id, GoalStateChanged(machine.snapshot())
                    )
                )
    finally:
        if rt._is_run_active(run_id, generation):
            rt._goal_runner = None
            rt._goal_check_progress = None
            machine = rt._goal
            goal_outcome: Literal["finished", "failed", "cancelled"] = (
                "finished"
                if machine is not None and machine.status == "achieved"
                else "cancelled"
            )
            await rt._emit(
                TurnEnded(
                    session_id=rt.session_id,
                    run_id=run_id,
                    outcome=goal_outcome,
                    source="goal",
                )
            )
        rt._finish_run(run_id, generation)


async def _handle_goal_event(rt: Any, run_id: int, event: GoalEvent) -> None:
    if isinstance(event, GoalRoundStarted):
        rt._phase = "goal_working"
        rt._goal_check_progress = None
        rt._streaming_text = False
        rt._emit_state()
    elif isinstance(event, GoalCheckStarted):
        rt._phase = "goal_verifying"
        rt._goal_check_progress = (event.index, event.total)
        rt._emit_state()
    elif isinstance(event, GoalWorkerEvent):
        await rt._apply_turn_event_state(run_id, event.event, pause_on_error=True)
    elif isinstance(event, GoalStateChanged):
        rt._emit_state()
    await rt._emit(GoalEventObserved(rt.session_id, run_id, event))


def goal_stop_error(
    machine: GoalStateMachine,
    session_id: str | None,
    files: Any,
    *,
    runner: Any = None,
    code: str | None = None,
) -> SnowError:
    """Map a non-achieved non-interactive goal run to its structured :class:`SnowError`."""
    if machine.status != "failed":
        machine.fail(machine.stop_reason)
    snapshot = machine.snapshot()
    stop_reason = snapshot.stop_reason
    error_code = code or STOP_ERROR_CODES.get(str(stop_reason), "goal_cancelled")
    if error_code == "goal_reviewer_failed" and runner is not None and runner.last_error:
        return attach_goal_details(runner.last_error, snapshot, session_id)
    if error_code == "goal_cancelled" and stop_reason == STOP_TURN_FAILED:
        error_code = "turn_failed"
    if error_code == "turn_failed" and runner is not None and runner.last_error:
        return attach_goal_details(runner.last_error, snapshot, session_id)
    stop_messages = {
        "max_rounds_reached": (
            f"The goal used all {snapshot.budget.max_rounds} worker rounds"
            " without reaching the criteria."
        ),
        "max_stalls_reached": (
            "The goal stalled for"
            f" {snapshot.budget.max_stalls} consecutive rounds without progress."
        ),
        "max_duration_reached": (
            "The goal reached the maximum active duration of"
            f" {snapshot.budget.max_duration_seconds:g}s."
        ),
        "reviewer_blocked": (
            "The independent reviewer judged the goal blocked and needs a"
            " human decision."
        ),
        "reviewer_failed": (
            "The reviewer round failed or could not produce a valid verdict"
            " twice in a row."
        ),
        "user_interrupted": "The goal loop was interrupted before finishing.",
        "user_paused": "The goal loop was interrupted before finishing.",
        "turn_failed": "The worker turn failed; the goal stopped.",
    }
    message = stop_messages.get(str(stop_reason), "The goal loop stopped.")
    return SnowError(
        error_code,
        message,
        next_steps=budget_next_steps(str(stop_reason)),
        details={
            "session_id": session_id,
            "files": [dict(item) for item in files_payload(files)],
            "goal": goal_to_public_dict(snapshot),
        },
    )


def attach_goal_details(
    error: SnowError, snapshot: Any, session_id: str | None
) -> SnowError:
    """Attach the session id and goal progress to an error raised inside a goal."""
    error.details = {
        **(error.details or {}),
        "session_id": session_id,
        "goal": goal_to_public_dict(snapshot),
    }
    return error


__all__ = [
    "STOP_ERROR_CODES",
    "attach_goal_details",
    "budget_next_steps",
    "clear_goal",
    "enqueue_goal_steering",
    "goal_stop_error",
    "launch_goal_run",
    "pause_goal",
    "recall_goal_steering",
    "resolve_reviewer_factory",
    "resume_goal",
    "start_goal",
]
