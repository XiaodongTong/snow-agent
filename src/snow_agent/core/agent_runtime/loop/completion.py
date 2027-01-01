"""One-shot completion evaluation over the runtime state groups."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ...agent_usage import attach_requested_usage
from ...errors import SnowError
from ..context import (
    ActivityState,
    EventHub,
    GoalState,
    InputState,
    SessionBinding,
    TaskAccumulator,
    TurnView,
)
from ..events import TaskCompleted
from ..goal.errors import goal_stop_error
from ..state import RuntimeOutcome


def _current_usage(binding: SessionBinding, view: TurnView) -> Any:
    if view.usage_snapshot is not None:
        return view.usage_snapshot
    return getattr(binding.session, "usage_snapshot", None)


async def wait_for_completion(
    *,
    binding: SessionBinding,
    activity: ActivityState,
    inputs: InputState,
    view: TurnView,
    goal: GoalState,
    task: TaskAccumulator,
    events: EventHub,
    pump: Callable[[], None],
) -> RuntimeOutcome:
    activity.ensure_loop()
    wake = activity.wake_event
    assert wake is not None
    deadline = activity.run_deadline
    while True:
        if activity.active_run is None and not activity.pump_scheduled:
            pump()
        outcome = _evaluate_completion(
            binding=binding, activity=activity, inputs=inputs, view=view, goal=goal, task=task,
            expired=activity.deadline_reached,
        )
        if outcome is not None:
            if task.files_incomplete:
                outcome = replace(outcome, files_incomplete=True)
                if outcome.error is not None:
                    outcome.error.details["files_incomplete"] = True
            await events.emit(TaskCompleted(outcome))
            return outcome
        if activity.closed:
            return RuntimeOutcome(
                ok=False,
                session_id=binding.session_id,
                entry=binding.entry,
                reply=task.reply,
                files=tuple(task.files),
                usage=_current_usage(binding, view),
                model_fallback_from=binding.info.model_fallback_from,
            )
        wake.clear()
        if deadline is None:
            await wake.wait()
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout=deadline - time.monotonic())
            except asyncio.TimeoutError:
                pass  # Re-evaluate the last committed turn at the absolute deadline.


def _evaluate_completion(
    *,
    binding: SessionBinding,
    activity: ActivityState,
    inputs: InputState,
    view: TurnView,
    goal: GoalState,
    task: TaskAccumulator,
    expired: bool,
) -> RuntimeOutcome | None:
    if not expired and (activity.active_run is not None or activity.pump_scheduled):
        return None
    usage = _current_usage(binding, view)
    if task.mode == "goal":
        return _evaluate_goal_completion(binding=binding, goal=goal, task=task, usage=usage)
    return _evaluate_turn_completion(
        binding=binding, inputs=inputs, task=task, usage=usage, expired=expired,
    )


def _evaluate_goal_completion(
    *, binding: SessionBinding, goal: GoalState, task: TaskAccumulator, usage: Any
) -> RuntimeOutcome:
    machine = goal.machine
    if machine is None:
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
        )
    snap = machine.snapshot()
    all_files = tuple(task.files)
    if task.persist_error is not None:
        err = task.persist_error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=all_files,
            usage=usage,
            goal=snap,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            persist_error=err,
            executed=True,
        )
    if snap.status == "achieved":
        return RuntimeOutcome(
            ok=True,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=all_files,
            usage=usage,
            goal=snap,
            model_fallback_from=binding.info.model_fallback_from,
        )
    error = goal_stop_error(
        machine,
        binding.session_id,
        all_files,
        runner=goal.last_runner,
    )
    attach_requested_usage(error.details, usage)
    return RuntimeOutcome(
        ok=False,
        session_id=binding.session_id,
        entry=binding.entry,
        reply=task.reply,
        files=all_files,
        usage=usage,
        goal=machine.snapshot(),
        model_fallback_from=binding.info.model_fallback_from,
        error=error,
    )


def _evaluate_turn_completion(
    *, binding: SessionBinding, inputs: InputState, task: TaskAccumulator, usage: Any,
    expired: bool,
) -> RuntimeOutcome | None:
    if task.persist_error is not None:
        err = task.persist_error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            persist_error=err,
            executed=True,
        )
    if task.error is not None:
        err = task.error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            executed=False,
        )
    if task.wait_cancelled:
        err = SnowError(
            "turn_cancelled",
            "The agent run was cancelled while waiting for background work.",
            next_steps=("Run the task again, or submit a smaller one.",),
            details={"files": list(task.files)},
        )
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            executed=False,
        )
    if expired and not task.committed:
        err = SnowError(
            "agent_run_timeout",
            "The agent run reached its deadline before committing a reply.",
            details={"files": list(task.files)},
        )
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            executed=False,
            deadline_reached=True,
        )
    if not expired and binding.pending_request is not None:
        recovery = binding.pending_request.recovery
        err = SnowError(
            "model_recovery_pending",
            recovery.reason + "." if recovery else "The session has an unfinished turn.",
            details={
                "session_id": binding.session_id,
                **({"recovery": recovery.public()} if recovery else {}),
                "files": list(task.files),
            },
        )
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=binding.session_id,
            entry=binding.entry,
            reply=task.reply,
            files=tuple(task.files),
            usage=usage,
            model_fallback_from=binding.info.model_fallback_from,
            error=err,
            executed=False,
        )
    if not expired:
        if not inputs.inbox_paused and inputs.inbox.has_pending:
            return None
        if not inputs.notifications_paused and binding.has_background_work():
            return None
    return RuntimeOutcome(
        ok=True,
        session_id=binding.session_id,
        entry=binding.entry,
        reply=task.reply,
        files=tuple(task.files),
        usage=usage,
        model_fallback_from=binding.info.model_fallback_from,
        deadline_reached=expired,
    )


__all__ = ["wait_for_completion"]
