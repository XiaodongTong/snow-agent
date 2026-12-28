"""Foreground built-in agent services: ``agent run`` as one task or a goal loop."""

from __future__ import annotations

import asyncio
import signal
import time
from collections.abc import Callable
from typing import Any

from ..agent_runtime import (
    ONESHOT_CAPABILITIES,
    AgentRuntime,
    RuntimeEvent,
    RuntimeSpec,
    TurnEnded,
    TurnEventObserved,
    TurnStarted,
)
from ..errors import SnowError
from ..logutil import log_event


def _watch_sigint(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> bool:
    """Route SIGINT to ``callback`` while the loop runs; ``False`` if unsupported."""
    try:
        loop.add_signal_handler(signal.SIGINT, callback)
    except (NotImplementedError, RuntimeError, ValueError):
        return False
    return True


def agent_run_task(
    task: str | None,
    config_path: str | None,
    model_id: str | None,
    cwd: str | None,
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
    reasoning: str | None = None,
    steer_socket: str | None = None,
    worktree: str | None = None,
    worktree_base: str | None = None,
    report_recovery: Callable[[str], None] | None = None,
    report_background_wait: Callable[[str], None] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run one foreground agent task and its background continuations.

    Finished turns persist in indexed JSONL files. Interruption or
    exit terminates the session's background commands and subagents.
    """
    deadline = time.monotonic() + timeout if timeout is not None else None

    from .. import agent_steer
    from ..agent_events import CompactionProgress, ModelRecoveryWait
    from ..agent_usage import attach_requested_usage, empty_usage_dict, usage_to_dict
    from .agent_worktrees import (
        resolve_startup_worktree,
        summarize_active_worktree,
        validate_worktree_options,
    )

    validate_worktree_options(
        worktree=worktree,
        worktree_base=worktree_base,
        session_id=session_id,
    )
    if task is not None and (not isinstance(task, str) or not task.strip()):
        raise SnowError(
            "invalid_task_input",
            "The task text is empty.",
            next_steps=("Pass a non-empty prompt to 'snow-agent agent run' or pipe it on stdin.",),
        )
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
            run_deadline=deadline,
        )
    )

    if report_recovery is not None:
        def _observe(event: RuntimeEvent) -> None:
            if not isinstance(event, TurnEventObserved):
                return
            inner = event.event
            if isinstance(inner, CompactionProgress):
                report_recovery(inner.message)
            elif isinstance(inner, ModelRecoveryWait) and inner.recovery is not None:
                report_recovery(f"{inner.recovery.reason} · retry at {inner.recovery.deadline}")

        runtime.subscribe(_observe)

    wait_notice: asyncio.TimerHandle | None = None
    if report_background_wait is not None:
        def _report_wait() -> None:
            if runtime.closed or runtime.turn_running:
                return
            names = [cmd.command_id for cmd in runtime.running_background_commands()]
            if runtime.has_running_subagents:
                names.append("Subagent")
            if names:
                report_background_wait("Waiting for background work to finish: " + ", ".join(names))

        def _track_wait(event: RuntimeEvent) -> None:
            nonlocal wait_notice
            if not isinstance(event, (TurnStarted, TurnEnded)):
                return
            if wait_notice is not None:
                wait_notice.cancel()
                wait_notice = None
            if (
                isinstance(event, TurnEnded) and event.outcome == "finished"
                and event.error is None and runtime.has_background_work
            ):
                wait_notice = asyncio.get_running_loop().call_later(5, _report_wait)

        runtime.subscribe(_track_wait)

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
            async with agent_steer.listen(runtime, steer_socket):
                if task is None:
                    runtime.retry_request()
                else:
                    runtime.submit(task)
                outcome = await runtime.wait_for_completion()
                if outcome.deadline_reached:
                    log_event(
                        "agent_run_deadline",
                        session_id=outcome.session_id,
                        background_ids=[
                            cmd.command_id for cmd in runtime.running_background_commands()
                        ],
                        active_turn=runtime.turn_running,
                        has_running_subagents=runtime.has_running_subagents,
                    )
                return outcome
        finally:
            if wait_notice is not None:
                wait_notice.cancel()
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
        cancelled = SnowError(
            "turn_cancelled",
            "The agent turn was cancelled before the model answered.",
            next_steps=("Run the task again, or submit a smaller one.",),
            details={"files": []},
        )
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

    entry = outcome.entry
    result: dict[str, Any] = {
        "session_id": outcome.session_id,
        "model": {"id": entry.id, "provider": entry.provider, "model": entry.model},
        "reply": outcome.reply,
        "files": [dict(item) for item in outcome.files],
        "usage": (
            usage_to_dict(outcome.usage) if outcome.usage is not None else empty_usage_dict()
        ),
    }
    if outcome.deadline_reached:
        result["deadline_reached"] = True
    if outcome.model_fallback_from:
        result["model_fallback_from"] = outcome.model_fallback_from
    if worktree_summary is not None:
        result["worktree"] = worktree_summary
    return result


def agent_run_goal(
    goal: str,
    *,
    criteria: Any,
    budget: Any,
    config_path: str | None = None,
    model_id: str | None = None,
    cwd: str | None = None,
    session_id: str | None = None,
    continue_latest: bool = False,
    reasoning: str | None = None,
    worktree: str | None = None,
    worktree_base: str | None = None,
    report_recovery: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one foreground goal loop (worker rounds until checks and the
    independent reviewer accept, or a budget stops it); see
    :mod:`snow_agent.core.agent_goal_service` for the contract."""
    from ..agent_goal_service import agent_run_goal as _impl

    return _impl(
        goal,
        criteria=criteria,
        budget=budget,
        config_path=config_path,
        model_id=model_id,
        cwd=cwd,
        session_id=session_id,
        continue_latest=continue_latest,
        reasoning=reasoning,
        worktree=worktree,
        worktree_base=worktree_base,
        report_recovery=report_recovery,
    )
