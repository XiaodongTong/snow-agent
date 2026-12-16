"""Non-interactive ``agent run --goal`` service orchestration.

Opens (or resumes) a built-in agent session exactly like ``agent_run_task``,
then drives a :class:`~snow_agent.core.agent_goal_verify.GoalRunner` in the
foreground until the goal is achieved or a budget / interruption stops it.
Every finished worker turn commits to the session store through the same
per-turn controller path as a normal run, so ``--continue`` / ``--session``
resume with the full conversation. Guardrail stops converge into structured
:class:`~snow_agent.core.errors.SnowError` codes carrying the full goal
snapshot in ``details.goal``; SIGINT first interrupts the in-flight worker
request, check process group or reviewer and then converges to
``goal_cancelled``.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent_capability_tools import AgentTools
from .agent_events import CompactionProgress, ModelRecoveryWait, TurnFinished
from .agent_goal import (
    STOP_TURN_FAILED,
    STOP_USER_INTERRUPTED,
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
    GoalWorkerEvent,
    goal_to_public_dict,
)
from .agent_goal_verify import REVIEWER_PRIMER, GoalRunner, ReadOnlyAgentTools
from .errors import SnowError

#: stop_reason -> ``goal_*`` error code for the non-interactive CLI.
_STOP_ERROR_CODES = {
    "max_rounds_reached": "goal_max_rounds_reached",
    "max_stalls_reached": "goal_max_stalls_reached",
    "max_duration_reached": "goal_max_duration_reached",
    "reviewer_blocked": "goal_reviewer_blocked",
    "reviewer_failed": "goal_reviewer_failed",
    "user_interrupted": "goal_cancelled",
    "user_paused": "goal_cancelled",
    "steering_pending_at_budget": "goal_max_rounds_reached",
}


def _watch_sigint(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> bool:
    """Route SIGINT to ``callback`` while the loop runs; ``False`` if unsupported.

    asyncio joins the check executor thread when ``asyncio.run`` unwinds, so
    a KeyboardInterrupt raised mid-check would block the exit until the check
    command ends on its own. Handling the signal inside the loop lets it
    interrupt the in-flight step first and converge through the normal stop
    path instead.
    """
    try:
        loop.add_signal_handler(signal.SIGINT, callback)
    except (NotImplementedError, RuntimeError, ValueError):
        return False
    return True


def _budget_next_steps(stop_reason: str | None) -> tuple[str, ...]:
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


def _default_build_session(entry: Any, tools: Any, **kwargs: Any) -> Any:
    """The real loop session; the service layer may inject its own seam."""
    from .agent_loop import AgentSession

    return AgentSession(entry, tools, **kwargs)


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
    """Run the goal loop in the foreground; returns the success payload.

    ``build_session`` is the loop-session construction seam;
    :mod:`snow_agent.core.services` injects the production piece (it is the
    only import direction, so the capability graph stays acyclic). Raises
    :class:`SnowError` with a ``goal_*`` code (and the full snapshot in
    ``details.goal``) when the loop stops on a guardrail or interruption.
    """
    from .agent_models import load_models_config, read_api_key, select_model
    from .agent_sessions import open_or_resume_session
    from .agent_usage import attach_requested_usage, empty_usage_dict, usage_to_dict

    make_session = build_session if build_session is not None else _default_build_session
    if not isinstance(goal, str) or not goal.strip():
        raise SnowError(
            "invalid_arguments",
            "The --goal text is empty.",
            next_steps=("Pass the objective with --goal 'TEXT'.",),
        )
    machine = GoalStateMachine(objective=goal, criteria=criteria, budget=budget)
    config = load_models_config(config_path)
    opened = open_or_resume_session(
        config=config,
        model_id=model_id,
        cwd=cwd,
        session_id=session_id,
        continue_latest=continue_latest,
        reasoning=reasoning,
        mode="run",
    )
    controller = opened.controller
    tools: Any = None
    try:
        controller.require_no_pending()
        entry = opened.entry
        api_key = read_api_key(entry)
        root = Path(opened.cwd)
        if not root.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {root} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        from .agent_prompt import DEFAULT_SYSTEM_PROMPT

        tools = AgentTools(root, model_config_path=config.config_path)
        session = make_session(
            entry,
            tools,
            primer=tools.primer(),
            thinking=opened.thinking,
            initial_history=opened.messages,
            session_id=controller.session_id,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
        )
        if controller.checkpoint is not None:
            session.checkpoint = controller.checkpoint

        def persist_turn(text: str, event: TurnFinished) -> None:
            controller.commit_finished_turn(
                session,
                user_text=text,
                reply=event.reply,
                files=event.files,
                entry=entry,
                thinking=opened.thinking,
            )

        reviewer_entry: Any = None
        if criteria.reviewer:
            reviewer_entry = (
                select_model(config, criteria.reviewer_model_id)
                if criteria.reviewer_model_id
                else entry
            )

        def reviewer_factory() -> tuple[Any, str]:
            assert reviewer_entry is not None
            import inspect

            kwargs: dict[str, Any] = {"primer": REVIEWER_PRIMER}
            try:
                params = inspect.signature(make_session).parameters
                if "assess_goal" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    kwargs["assess_goal"] = False
            except (TypeError, ValueError):
                pass
            reviewer_session = make_session(
                reviewer_entry,
                ReadOnlyAgentTools(root),
                **kwargs,
            )
            return reviewer_session, read_api_key(reviewer_entry)

        machine.start()
        runner = GoalRunner(
            machine=machine,
            worker_session=session,
            worker_api_key=api_key,
            workspace_root=root,
            reviewer_factory=reviewer_factory,
            persist_turn=persist_turn,
            worker_turn=lambda text, key, **kwargs: controller.run_turn(
                session, text, key, owner="goal", **kwargs
            ),
        )
        replies: list[str] = []

        async def _drive() -> None:
            loop = asyncio.get_running_loop()
            interrupted = False

            def _on_sigint() -> None:
                nonlocal interrupted
                if interrupted:
                    # A further ctrl+c stops waiting for the clean convergence.
                    loop.remove_signal_handler(signal.SIGINT)
                    return
                interrupted = True
                runner.request_pause(STOP_USER_INTERRUPTED)

            watched = _watch_sigint(loop, _on_sigint)
            try:
                async for event in runner.run("round"):
                    if isinstance(event, GoalWorkerEvent) and isinstance(
                        event.event, TurnFinished
                    ):
                        replies.append(event.event.reply)
                    if isinstance(event, GoalWorkerEvent) and report_recovery is not None:
                        wait = event.event
                        if isinstance(wait, CompactionProgress):
                            report_recovery(wait.message)
                        if isinstance(wait, ModelRecoveryWait) and wait.recovery is not None:
                            reason = wait.recovery.reason
                            report_recovery(f"{reason} · retry at {wait.recovery.deadline}")
            finally:
                if watched:
                    loop.remove_signal_handler(signal.SIGINT)
                close = getattr(session, "close_subagents", None)
                if callable(close):
                    await close()

        try:
            asyncio.run(_drive())
        except KeyboardInterrupt:
            if machine.status in ("working", "verifying"):
                machine.pause(STOP_USER_INTERRUPTED)
            cancelled = _stop_error(
                machine,
                controller.session_id,
                tools.changed_files(),
                code="goal_cancelled",
                runner=runner,
            )
            attach_requested_usage(cancelled.details, getattr(session, "usage_snapshot", None))
            raise cancelled from None
    finally:
        if tools is not None:
            tools.close()
        controller.close()
    snapshot = machine.snapshot()
    snapshot_usage = getattr(session, "usage_snapshot", None)
    if snapshot.status != "achieved":
        error = _stop_error(machine, controller.session_id, tools.changed_files(), runner=runner)
        attach_requested_usage(error.details, snapshot_usage)
        raise error
    last_round = snapshot.rounds[-1] if snapshot.rounds else None
    fallback_reply = (
        last_round.review.summary
        if last_round and last_round.review and last_round.review.summary
        else (last_round.worker_reply_preview if last_round else "")
    )
    result: dict[str, Any] = {
        "session_id": controller.session_id,
        "model": {"id": entry.id, "provider": entry.provider, "model": entry.model},
        "reply": replies[-1] if replies else fallback_reply,
        "files": [
            {"path": item.path, "change": item.change} for item in tools.changed_files()
        ],
        "goal": goal_to_public_dict(snapshot),
    }
    result["usage"] = (
        usage_to_dict(snapshot_usage) if snapshot_usage is not None else empty_usage_dict()
    )
    if opened.model_fallback_from:
        result["model_fallback_from"] = opened.model_fallback_from
    return result


def _stop_error(
    machine: GoalStateMachine,
    session_id: str,
    files: tuple[Any, ...],
    *,
    runner: Any = None,
    code: str | None = None,
) -> SnowError:
    """The structured guardrail error carrying the goal progress.

    Nothing in this process resumes the loop, so the goal leaves as
    ``failed`` (the interactive chat keeps a stopped loop ``paused`` for
    ``/goal resume``).
    """
    if machine.status != "failed":
        machine.fail(machine.stop_reason)
    snapshot = machine.snapshot()
    stop_reason = snapshot.stop_reason
    error_code = code or _STOP_ERROR_CODES.get(str(stop_reason), "goal_cancelled")
    if error_code == "goal_reviewer_failed" and runner is not None and runner.last_error:
        return _with_goal(runner.last_error, snapshot, session_id)
    if error_code == "goal_cancelled" and stop_reason == STOP_TURN_FAILED:
        error_code = "turn_failed"
    if error_code == "turn_failed" and runner is not None and runner.last_error:
        return _with_goal(runner.last_error, snapshot, session_id)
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
        next_steps=_budget_next_steps(str(stop_reason)),
        details={
            "session_id": session_id,
            "files": [{"path": item.path, "change": item.change} for item in files],
            "goal": goal_to_public_dict(snapshot),
        },
    )


def _with_goal(error: SnowError, snapshot: Any, session_id: str) -> SnowError:
    """Attach the session and goal progress to an error raised inside the loop."""
    error.details = {
        **(error.details or {}),
        "session_id": session_id,
        "goal": goal_to_public_dict(snapshot),
    }
    return error
