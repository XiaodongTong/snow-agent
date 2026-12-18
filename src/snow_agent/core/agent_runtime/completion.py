"""One-shot completion evaluation for :class:`AgentRuntime`."""

from __future__ import annotations

from typing import Any

from ..agent_usage import attach_requested_usage
from ..errors import SnowError
from .goal_driver import goal_stop_error
from .state import RuntimeOutcome
from .turn_runner import files_payload


def evaluate_completion(rt: Any) -> RuntimeOutcome | None:
    """Return a terminal :class:`RuntimeOutcome` once all work for the task has converged."""
    if rt._active_run is not None or rt._pump_scheduled:
        return None
    usage = rt._current_usage()
    if rt._task_mode == "goal":
        return _evaluate_goal_completion(rt, usage)
    return _evaluate_turn_completion(rt, usage)


def _evaluate_goal_completion(rt: Any, usage: Any) -> RuntimeOutcome:
    machine = rt._goal
    if machine is None:
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=tuple(rt._task_files),
            usage=usage,
            model_fallback_from=rt._info.model_fallback_from,
        )
    snap = machine.snapshot()
    all_files = files_payload(rt._changed_files_from_tools())
    if rt._task_persist_error is not None:
        err = rt._task_persist_error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=all_files,
            usage=usage,
            goal=snap,
            model_fallback_from=rt._info.model_fallback_from,
            error=err,
            persist_error=err,
            executed=True,
        )
    if snap.status == "achieved":
        return RuntimeOutcome(
            ok=True,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=all_files,
            usage=usage,
            goal=snap,
            model_fallback_from=rt._info.model_fallback_from,
        )
    error = goal_stop_error(
        machine,
        rt.session_id,
        all_files,
        runner=rt._last_goal_runner,
    )
    attach_requested_usage(error.details, usage)
    return RuntimeOutcome(
        ok=False,
        session_id=rt.session_id,
        entry=rt._entry,
        reply=rt._task_reply,
        files=all_files,
        usage=usage,
        goal=machine.snapshot(),
        model_fallback_from=rt._info.model_fallback_from,
        error=error,
    )


def _evaluate_turn_completion(rt: Any, usage: Any) -> RuntimeOutcome | None:
    if rt._task_persist_error is not None:
        err = rt._task_persist_error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=tuple(rt._task_files),
            usage=usage,
            model_fallback_from=rt._info.model_fallback_from,
            error=err,
            persist_error=err,
            executed=True,
        )
    if rt._task_error is not None:
        err = rt._task_error
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=tuple(rt._task_files),
            usage=usage,
            model_fallback_from=rt._info.model_fallback_from,
            error=err,
            executed=False,
        )
    if rt._task_wait_cancelled:
        err = SnowError(
            "turn_cancelled",
            "The agent run was cancelled while waiting for background work.",
            next_steps=("Run the task again, or submit a smaller one.",),
            details={"files": list(rt._task_files)},
        )
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=tuple(rt._task_files),
            usage=usage,
            model_fallback_from=rt._info.model_fallback_from,
            error=err,
            executed=False,
        )
    if rt.pending_request is not None:
        err = SnowError(
            "model_recovery_pending",
            rt.pending_request.recovery.reason + ".",
            details={
                "session_id": rt.session_id,
                "recovery": rt.pending_request.recovery.public(),
                "files": list(rt._task_files),
            },
        )
        attach_requested_usage(err.details, usage)
        return RuntimeOutcome(
            ok=False,
            session_id=rt.session_id,
            entry=rt._entry,
            reply=rt._task_reply,
            files=tuple(rt._task_files),
            usage=usage,
            model_fallback_from=rt._info.model_fallback_from,
            error=err,
            executed=False,
        )
    if not rt._inbox_paused and rt._inbox.has_pending:
        return None
    if not rt._notifications_paused and rt._has_background_work():
        return None
    return RuntimeOutcome(
        ok=True,
        session_id=rt.session_id,
        entry=rt._entry,
        reply=rt._task_reply,
        files=tuple(rt._task_files),
        usage=usage,
        model_fallback_from=rt._info.model_fallback_from,
    )


__all__ = ["evaluate_completion"]
