"""Foreground built-in agent services: ``agent run`` as one task or a goal loop."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import SnowError


def _build_session(
    entry: Any,
    tools: Any,
    limits: Any | None = None,
    primer: str | None = None,
    thinking: Any | None = None,
    initial_history: Any = (),
    session_id: str | None = None,
    system_prompt: str | None = None,
    assess_goal: bool = True,
) -> Any:
    """The AgentSession construction seam; tests replace this with a fake."""
    from ..agent_loop import AgentSession

    return AgentSession(
        entry,
        tools,
        limits=limits,
        thinking=thinking,
        primer=primer,
        initial_history=initial_history,
        session_id=session_id,
        system_prompt=system_prompt,
        assess_goal=assess_goal,
    )


def _call_session_factory(
    factory: Any,
    entry: Any,
    tools: Any,
    *,
    limits: Any | None = None,
    primer: Any | None = None,
    thinking: Any | None = None,
    initial_history: Any = (),
    session_id: str | None = None,
    system_prompt: str | None = None,
    assess_goal: bool | None = None,
) -> Any:
    """Invoke the session factory seam, passing only accepted keyword args.

    Tests monkeypatch ``_build_session`` with fakes of several vintages, from
    the pre-persistence ``(entry, tools, limits, primer)`` shape to the full
    keyword set; each accepted name is forwarded, the rest dropped.
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return factory(entry, tools, limits, primer)
    kwargs = {}
    pairs: list[tuple[str, Any]] = [
        ("limits", limits),
        ("primer", primer),
        ("thinking", thinking),
        ("initial_history", initial_history),
        ("session_id", session_id),
        ("system_prompt", system_prompt),
    ]
    if assess_goal is not None:
        pairs.append(("assess_goal", assess_goal))
    for name, value in pairs:
        if name in params:
            kwargs[name] = value
    if not kwargs:
        return factory(entry, tools, limits, primer)
    return factory(entry, tools, **kwargs)


def _files_payload(files: Any) -> list[dict[str, str]]:
    """The ``[{path, change}]`` detail entries for a turn's FileChange tuple."""
    return [{"path": change.path, "change": change.change} for change in files]


async def _consume_one_turn(
    session: Any,
    task_text: str,
    api_key: str,
    *,
    initial_notifications: tuple[Any, ...] = (),
    stream: Any = None,
    report_recovery: Callable[[str], None] | None = None,
    timing: TaskTiming | None = None,
) -> dict[str, Any]:
    """Run one turn and reduce its events to the final reply and changed files.

    The turn generator is always iterated to its natural end (never abandoned
    at a terminal event), so closing it never throws GeneratorExit back into
    the running loop. ``usage`` carries the terminal event's usage snapshot,
    ``None`` for sessions (or test fakes) predating usage tracking.
    """
    from ..agent_events import (
        CompactionProgress,
        ModelRecoveryWait,
        TextDelta,
        TurnCancelled,
        TurnFailed,
        TurnFinished,
    )
    from ..agent_task_ledger import TaskTiming
    from ..agent_usage import attach_requested_usage

    outcome: dict[str, Any] | SnowError | None = None
    if stream is None:
        stream = (
            session.run_turn(task_text, api_key, initial_notifications=initial_notifications)
            if initial_notifications else session.run_turn(task_text, api_key)
        )
    async for event in stream:
        if timing is not None:
            timing.observe(event)
        if isinstance(event, TextDelta):
            continue
        if isinstance(event, CompactionProgress) and report_recovery is not None:
            report_recovery(event.message)
        if isinstance(event, ModelRecoveryWait) and report_recovery is not None:
            if event.recovery is not None:
                report_recovery(f"{event.recovery.reason} · retry at {event.recovery.deadline}")
        if isinstance(event, TurnFinished):
            outcome = {
                "reply": event.reply,
                "files": _files_payload(event.files),
                "usage": getattr(event, "usage", None),
            }
        elif isinstance(event, TurnFailed):
            details = {"files": _files_payload(event.files)}
            if event.stall_reason:
                details["stall_reason"] = event.stall_reason
            if getattr(event, "blocked", None) is not None:
                details["blocked"] = event.blocked.public()
            if event.recovery is not None:
                details["recovery"] = event.recovery.public()
            outcome = SnowError(
                event.code,
                event.message,
                next_steps=event.next_steps,
                details=details,
            )
        elif isinstance(event, TurnCancelled):
            outcome = SnowError(
                "turn_cancelled",
                "The agent turn was cancelled before the model answered.",
                next_steps=("Run the task again, or submit a smaller one.",),
                details={"files": _files_payload(event.files)},
            )
    if outcome is None:
        raise SnowError(
            "model_stream_interrupted",
            "The agent turn ended without a terminal event.",
            next_steps=("Retry the task; if it persists, switch models.",),
        )
    if isinstance(outcome, SnowError):
        attach_requested_usage(outcome.details, getattr(session, "usage_snapshot", None))
        raise outcome
    return outcome


def _attach_run_facts(err: SnowError, session: Any, timing: Any) -> None:
    """Usage and in-process spans leave with the process, including on cancel."""
    from ..agent_task_ledger import task_timing_payload
    from ..agent_usage import attach_requested_usage

    attach_requested_usage(err.details, getattr(session, "usage_snapshot", None))
    err.details["task_timing"] = task_timing_payload(
        timing, getattr(session, "conversation_history", None)
    )


def _merge_file_entries(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> None:
    seen = {item["path"] for item in existing}
    for item in incoming:
        if item["path"] not in seen:
            existing.append(item)
            seen.add(item["path"])


def agent_run_task(
    task: str | None,
    config_path: str | None,
    model_id: str | None,
    cwd: str | None,
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
    reasoning: str | None = None,
    report_recovery: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one foreground agent task and its background continuations.

    Finished turns persist into ``agent_sessions.sqlite3``. Interruption or
    exit terminates the session's background commands and subagents.
    """
    from ..agent_background import run_turns_until_background_done
    from ..agent_capability_tools import AgentTools
    from ..agent_models import load_models_config, read_api_key
    from ..agent_sessions import open_or_resume_session

    if task is not None and (not isinstance(task, str) or not task.strip()):
        raise SnowError(
            "invalid_task_input",
            "The task text is empty.",
            next_steps=("Pass the task with --task 'TEXT'.",),
        )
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
    all_files: list[dict[str, Any]] = []
    try:
        resume = task is None
        if resume:
            if controller.pending is None:
                raise SnowError(
                    "model_recovery_not_found", "The session has no pending model request.",
                    next_steps=("Pass --task TEXT to start a new turn.",),
                    details={"session_id": controller.session_id},
                )
            task = controller.pending.user_text
        else:
            controller.require_no_pending()
        assert task is not None
        entry = opened.entry
        api_key = read_api_key(entry)
        root = Path(opened.cwd)
        if not root.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {root} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        from ..agent_prompt import DEFAULT_SYSTEM_PROMPT
        from ..agent_task_ledger import TaskTiming, task_timing_payload

        tools = AgentTools(root, model_config_path=config.config_path)
        timing = TaskTiming()
        session = _call_session_factory(
            _build_session,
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
        # A task written as an explicit /{skill-name} command reaches the
        # model with the skill body; the stored turn keeps the command text.
        invocation = tools.resolve_skill(task) if not resume else None
        model_task = invocation.text if invocation is not None else task
        first_turn = True

        def _commit(user_text: str, completed: dict[str, Any]) -> None:
            nonlocal first_turn
            controller.commit_finished_turn(
                session,
                user_text=task if first_turn else user_text,
                reply=completed["reply"],
                files=completed["files"],
                entry=entry,
                thinking=opened.thinking,
            )
            first_turn = False

        async def _consume(
            current: Any, prompt: str, key: str, *, initial_notifications: tuple[Any, ...] = ()
        ) -> dict[str, Any]:
            original = task if first_turn else prompt
            stream = controller.run_turn(
                current, original, key, model_text=prompt,
                resume=resume and first_turn, initial_notifications=initial_notifications,
            )
            try:
                return await _consume_one_turn(
                    current, prompt, key, stream=stream, report_recovery=report_recovery,
                    timing=timing,
                )
            except SnowError as err:
                if err.code == "turn_stalled":
                    err.details["session_id"] = controller.session_id
                    err.next_steps = (
                        f"Continue with agent run --session {controller.session_id} --task TEXT"
                        " and supply a narrower task or new evidence.",
                    )
                if controller.pending is not None:
                    err.details.setdefault("session_id", controller.session_id)
                    err.details.setdefault("recovery", controller.pending.recovery.public())
                raise

        try:
            turn = asyncio.run(
                run_turns_until_background_done(
                    session=session,
                    task=model_task,
                    api_key=api_key,
                    consume_turn=_consume,
                    commit_turn=_commit,
                    on_files=lambda incoming: _merge_file_entries(all_files, incoming),
                    all_files_fn=lambda: list(all_files),
                    on_background_wait=timing.await_background,
                )
            )
        except SnowError as err:
            _attach_run_facts(err, session, timing)
            raise
        except KeyboardInterrupt:
            cancelled = SnowError(
                "turn_cancelled",
                "The agent turn was cancelled before the model answered.",
                next_steps=("Run the task again, or submit a smaller one.",),
                details={"files": list(all_files)},
            )
            _attach_run_facts(cancelled, session, timing)
            raise cancelled from None
    finally:
        if tools is not None:
            tools.close()
        controller.close()
    result = {
        "session_id": controller.session_id,
        "model": {"id": entry.id, "provider": entry.provider, "model": entry.model},
        "reply": turn["reply"],
        "files": all_files,
    }
    from ..agent_usage import empty_usage_dict, usage_to_dict

    snapshot = turn.get("usage")
    result["usage"] = usage_to_dict(snapshot) if snapshot is not None else empty_usage_dict()
    result["task_timing"] = task_timing_payload(
        timing, getattr(session, "conversation_history", None)
    )
    if opened.model_fallback_from:
        result["model_fallback_from"] = opened.model_fallback_from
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
        report_recovery=report_recovery,
        build_session=lambda entry, tools, **kwargs: _call_session_factory(
            _build_session, entry, tools, **kwargs
        ),
    )

