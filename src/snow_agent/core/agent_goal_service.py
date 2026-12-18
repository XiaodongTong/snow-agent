"""Non-interactive ``agent run --goal`` service orchestration.

Delegates root-session assembly, worker turns, background delivery, checks,
reviewer isolation and single-point persistence to :class:`AgentRuntime`,
wrapping the runtime with SIGINT forwarding and CLI result/error mapping.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable
from typing import Any

from .agent_events import CompactionProgress, ModelRecoveryWait
from .agent_goal import (
    STOP_USER_INTERRUPTED,
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
    GoalWorkerEvent,
    goal_to_public_dict,
)
from .agent_runtime import (
    ONESHOT_CAPABILITIES,
    STOP_ERROR_CODES,
    AgentRuntime,
    GoalEventObserved,
    RuntimeEvent,
    RuntimeSpec,
    budget_next_steps,
    goal_stop_error,
)
from .errors import SnowError

#: Re-exported for compatibility with callers referencing the error map.
_STOP_ERROR_CODES = STOP_ERROR_CODES
_budget_next_steps = budget_next_steps
_stop_error = goal_stop_error


def _watch_sigint(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> bool:
    """Route SIGINT to ``callback`` while the loop runs; ``False`` if unsupported."""
    try:
        loop.add_signal_handler(signal.SIGINT, callback)
    except (NotImplementedError, RuntimeError, ValueError):
        return False
    return True


def agent_run_goal(
    goal: str,
    *,
    criteria: GoalCriteria,
    budget: GoalBudget,
    config_path: str | None = None,
    model_id: str | None = None,
    cwd: str | None = None,
    session_id: str | None = None,
    continue_latest: bool = False,
    reasoning: str | None = None,
    report_recovery: Callable[[str], None] | None = None,
    build_session: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the goal loop in the foreground via :class:`AgentRuntime`."""
    from .agent_usage import attach_requested_usage, empty_usage_dict, usage_to_dict

    if not isinstance(goal, str) or not goal.strip():
        raise SnowError(
            "invalid_arguments",
            "The --goal text is empty.",
            next_steps=("Pass the objective with --goal 'TEXT'.",),
        )
    # Validate goal spec before opening a session or taking a lock.
    GoalStateMachine(objective=goal, criteria=criteria, budget=budget)

    runtime = AgentRuntime.open(
        RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES,
            config_path=config_path,
            model_id=model_id,
            cwd=cwd,
            session_id=session_id,
            continue_latest=continue_latest,
            reasoning=reasoning,
            session_factory=build_session,
            reviewer_session_factory=build_session,
        )
    )

    if report_recovery is not None:
        def _observe(event: RuntimeEvent) -> None:
            if not isinstance(event, GoalEventObserved):
                return
            if isinstance(event.event, GoalWorkerEvent):
                wait = event.event.event
                if isinstance(wait, CompactionProgress):
                    report_recovery(wait.message)
                elif isinstance(wait, ModelRecoveryWait) and wait.recovery is not None:
                    reason = wait.recovery.reason
                    report_recovery(f"{reason} · retry at {wait.recovery.deadline}")

        runtime.subscribe(_observe)

    async def _drive() -> Any:
        loop = asyncio.get_running_loop()
        runtime.attach_loop(loop)
        interrupted = False

        def _on_sigint() -> None:
            nonlocal interrupted
            if interrupted:
                loop.remove_signal_handler(signal.SIGINT)
                return
            interrupted = True
            runtime.stop()

        watched = _watch_sigint(loop, _on_sigint)
        try:
            runtime.start_goal(goal, criteria, budget)
            return await runtime.wait_for_completion()
        finally:
            if watched:
                loop.remove_signal_handler(signal.SIGINT)
            await runtime.close()

    try:
        outcome = asyncio.run(_drive())
    except KeyboardInterrupt:
        snap = runtime.snapshot()
        machine = runtime._goal
        if machine is not None and machine.status in ("working", "verifying"):
            machine.pause(STOP_USER_INTERRUPTED)
        cancelled = (
            goal_stop_error(
                machine,
                runtime.session_id,
                runtime._changed_files_from_tools(),
                code="goal_cancelled",
                runner=runtime._last_goal_runner,
            )
            if machine is not None
            else SnowError(
                "goal_cancelled",
                "The goal loop was interrupted before finishing.",
                details={"session_id": runtime.session_id},
            )
        )
        attach_requested_usage(cancelled.details, snap.usage)
        runtime.close_sync()
        raise cancelled from None
    except BaseException:
        runtime.close_sync()
        raise

    if not outcome.ok:
        assert outcome.error is not None
        attach_requested_usage(outcome.error.details, outcome.usage)
        raise outcome.error

    assert outcome.goal is not None
    entry = outcome.entry
    result: dict[str, Any] = {
        "session_id": outcome.session_id,
        "model": {"id": entry.id, "provider": entry.provider, "model": entry.model},
        "reply": outcome.reply,
        "files": [dict(item) for item in outcome.files],
        "goal": goal_to_public_dict(outcome.goal),
        "usage": (
            usage_to_dict(outcome.usage) if outcome.usage is not None else empty_usage_dict()
        ),
    }
    if outcome.model_fallback_from:
        result["model_fallback_from"] = outcome.model_fallback_from
    return result
