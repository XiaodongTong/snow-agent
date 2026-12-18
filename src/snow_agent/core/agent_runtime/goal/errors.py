"""Goal stop-reason to structured error mapping for non-interactive hosts."""

from __future__ import annotations

from typing import Any

from ...agent_goal import STOP_TURN_FAILED, GoalStateMachine, goal_to_public_dict
from ...errors import SnowError
from ..loop.single_turn import files_payload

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
    "goal_stop_error",
]
