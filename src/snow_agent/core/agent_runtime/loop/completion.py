"""One-shot completion evaluation over the runtime state groups."""

from __future__ import annotations

from typing import Any

from ...agent_usage import attach_requested_usage
from ...errors import SnowError
from ..context import (
    ActivityState,
    GoalState,
    InputState,
    SessionBinding,
    TaskAccumulator,
    TurnView,
)
from ..goal.errors import goal_stop_error
from ..state import RuntimeOutcome
from .single_turn import files_payload


def _current_usage(binding: SessionBinding, view: TurnView) -> Any:
    if view.usage_snapshot is not None:
        return view.usage_snapshot
    return getattr(binding.session, "usage_snapshot", None)


def evaluate_completion(
    *,
    binding: SessionBinding,
    activity: ActivityState,
    inputs: InputState,
    view: TurnView,
    goal: GoalState,
    task: TaskAccumulator,
) -> RuntimeOutcome | None:
    """Return a terminal :class:`RuntimeOutcome` once all work for the task has converged."""
    if activity.active_run is not None or activity.pump_scheduled:
        return None
    usage = _current_usage(binding, view)
    if task.mode == "goal":
        return _evaluate_goal_completion(binding=binding, goal=goal, task=task, usage=usage)
    return _evaluate_turn_completion(binding=binding, inputs=inputs, task=task, usage=usage)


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
    all_files = files_payload(binding.changed_files())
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
    *, binding: SessionBinding, inputs: InputState, task: TaskAccumulator, usage: Any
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
    if binding.pending_request is not None:
        err = SnowError(
            "model_recovery_pending",
            binding.pending_request.recovery.reason + ".",
            details={
                "session_id": binding.session_id,
                "recovery": binding.pending_request.recovery.public(),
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
    )


__all__ = ["evaluate_completion"]
