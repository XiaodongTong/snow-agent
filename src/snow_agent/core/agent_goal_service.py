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
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
    GoalWorkerEvent,
    goal_to_public_dict,
)
from .agent_runtime import (
    ONESHOT_CAPABILITIES,
    AgentRuntime,
    GoalEventObserved,
    RuntimeEvent,
    RuntimeSpec,
)
from .errors import SnowError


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
    worktree: str | None = None,
    worktree_base: str | None = None,
    report_recovery: Callable[[str], None] | None = None,
    build_session: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the goal loop in the foreground via :class:`AgentRuntime`."""
    from .agent_usage import attach_requested_usage, empty_usage_dict, usage_to_dict
    from .services.agent_worktrees import (
        resolve_startup_worktree,
        summarize_active_worktree,
        validate_worktree_options,
    )

    validate_worktree_options(
        worktree=worktree,
        worktree_base=worktree_base,
        session_id=session_id,
    )
    if not isinstance(goal, str) or not goal.strip():
        raise SnowError(
            "invalid_arguments",
            "The goal objective is empty.",
            next_steps=("Pass a prompt before --goal or pipe the objective on stdin.",),
        )
    # Validate goal spec before opening a session or taking a lock.
    GoalStateMachine(objective=goal, criteria=criteria, budget=budget)

    effective_cwd, ensured = resolve_startup_worktree(
        cwd=cwd,
        worktree=worktree,
        worktree_base=worktree_base,
        session_id=session_id,
        continue_latest=continue_latest,
    )
    runtime = AgentRuntime.open(
        RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES,
            config_path=config_path,
            model_id=model_id,
            cwd=effective_cwd,
            session_id=session_id,
            continue_latest=continue_latest,
            reasoning=reasoning,
            worktree=ensured.context if ensured is not None else None,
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

    worktree_summary: dict[str, Any] | None = None

    async def _drive() -> Any:
        nonlocal worktree_summary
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
            try:
                worktree_summary = summarize_active_worktree(
                    runtime.worktree, ensured=ensured
                )
            finally:
                await runtime.close()

    try:
        outcome = asyncio.run(_drive())
    except KeyboardInterrupt:
        snap = runtime.snapshot()
        if worktree_summary is None:
            worktree_summary = summarize_active_worktree(runtime.worktree, ensured=ensured)
        cancelled = runtime.goal_interruption_error()
        attach_requested_usage(cancelled.details, snap.usage)
        if worktree_summary is not None:
            cancelled.details["worktree"] = worktree_summary
        runtime.close_sync()
        raise cancelled from None
    except BaseException:
        runtime.close_sync()
        raise

    if not outcome.ok:
        assert outcome.error is not None
        attach_requested_usage(outcome.error.details, outcome.usage)
        if worktree_summary is not None:
            outcome.error.details["worktree"] = worktree_summary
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
    if worktree_summary is not None:
        result["worktree"] = worktree_summary
    return result
