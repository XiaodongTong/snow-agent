"""Limits, model selection and lifecycle for an in-process subagent tree."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .agent_background import (
    BackgroundCommandManager,
    BackgroundDelivery,
    format_background_notification,
)
from .agent_events import TurnCancelled, TurnFailed, TurnFinished
from .agent_models import ModelEntry, ThinkingChoice, load_models_config, thinking_choices
from .agent_subagent_roles import SubagentRole
from .agent_tool_results import bounded_subagent_result
from .errors import SnowError

MAX_SUBAGENT_DEPTH = 1
MAX_CONCURRENT_SUBAGENTS = 4


@dataclass(frozen=True)
class SubagentOutcome:
    status: Literal["completed", "failed", "cancelled"]
    reply: str = ""
    error: tuple[str, str] | None = None


SUBAGENT_CANCELLED = SubagentOutcome(
    "cancelled", error=("turn_cancelled", "The subagent was cancelled.")
)


def resolve_subagent_model(
    role: SubagentRole,
    entry: ModelEntry,
    thinking: ThinkingChoice | None,
    config_path: Path | None,
) -> tuple[ModelEntry, ThinkingChoice | None]:
    if role.model != "default":
        config = load_models_config(config_path)
        provider, _, model = role.model.partition("/")
        matches = [item for item in config.entries if item.id == role.model]
        if not matches:
            matches = [
                item for item in config.entries if (item.provider, item.model) == (provider, model)
            ]
        if len(matches) != 1:
            problem = "is ambiguous" if matches else "is not configured"
            raise SnowError(
                "model_not_found",
                f"{role.path}: model {role.model!r} {problem} in {config.config_path}.",
            )
        entry = matches[0]

    choices = thinking_choices(entry)

    def name(choice: ThinkingChoice) -> str:
        return choice.label.removeprefix("thinking: ")

    if role.thinking == "default":
        if thinking is None or thinking in choices:
            return entry, thinking
        requested = name(thinking)
    else:
        for choice in choices:
            if role.thinking == name(choice) or (
                choice.kind == "budget" and role.thinking == str(choice.budget_tokens)
            ):
                return entry, choice
        requested = role.thinking
    supported = ", ".join(name(choice) for choice in choices) or "(no explicit levels)"
    raise SnowError(
        "subagent_thinking_unsupported",
        f"{role.path}: model {entry.id!r} cannot use thinking level {requested!r}. "
        f"Supported levels: {supported}.",
    )


def parse_subagent_args(params: dict[str, Any]) -> tuple[str, str, bool]:
    if not isinstance(params, dict) or set(params) - {"role", "task", "background"}:
        raise SnowError("invalid_params", "Subagent expects role, task and optional background.")
    role, task, background = params.get("role"), params.get("task"), params.get("background", False)
    for name, value in (("role", role), ("task", task)):
        if not isinstance(value, str) or not value.strip():
            raise SnowError("invalid_params", f"'{name}' must be a non-empty string.")
    if not isinstance(background, bool):
        raise SnowError("invalid_params", "'background' must be a boolean.")
    return role, task, background


async def run_subagent_to_completion(child: Any, task: str, api_key: str) -> SubagentOutcome:
    """Run a private initial turn and settle all of its background continuations."""
    notifications: tuple[BackgroundDelivery, ...] = ()
    try:
        while True:
            terminal: TurnFinished | TurnFailed | TurnCancelled | None = None
            async for event in child.run_turn(
                task, api_key, initial_notifications=notifications
            ):
                if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
                    terminal = event
            if isinstance(terminal, TurnFailed):
                return SubagentOutcome("failed", error=(terminal.code, terminal.message))
            if isinstance(terminal, TurnCancelled):
                return SUBAGENT_CANCELLED
            if not isinstance(terminal, TurnFinished):
                raise SnowError("model_stream_interrupted", "The subagent turn did not finish.")
            delivery = None
            while child._background and not child._cancel_event.is_set():
                delivery = child._background.pop_next_delivery()
                if delivery is not None:
                    break
                if not (
                    child._background.has_running or child._background.has_pending_deliveries
                ):
                    break
                await child._background.wait_for_change(cancel_event=child._cancel_event)
            if child._cancel_event.is_set():
                return SUBAGENT_CANCELLED
            if delivery is None:
                return SubagentOutcome("completed", reply=terminal.reply)
            task = format_background_notification(delivery)
            notifications = (delivery,)
    finally:
        await child.close_subagents()
        await asyncio.to_thread(child.terminate_all_background, reset=True)


@dataclass
class _Run:
    cancel: Callable[[], None]
    job: asyncio.Task[dict[str, Any]] | None = None
    cancelled: bool = False


class SubagentTree:
    """One capacity pool for all descendants, accessed only on the session loop."""

    def __init__(self) -> None:
        self.running = 0

    def check_capacity(self, depth: int) -> None:
        if depth >= MAX_SUBAGENT_DEPTH:
            raise SnowError(
                "subagent_depth_limit", f"The maximum subagent depth is {MAX_SUBAGENT_DEPTH}."
            )
        if self.running >= MAX_CONCURRENT_SUBAGENTS:
            raise SnowError(
                "subagent_concurrency_limit",
                f"At most {MAX_CONCURRENT_SUBAGENTS} subagents can run in this session tree.",
            )


class SubagentRuns:
    """The direct children of one session. Each child owns its own descendants."""

    def __init__(self, background: BackgroundCommandManager) -> None:
        self._runs: dict[str, _Run] = {}
        self._background = background
        self._closed = False

    @property
    def has_running(self) -> bool:
        return bool(self._runs)

    def cancel(self, *, closing: bool = False) -> None:
        self._closed |= closing
        for run in self._runs.values():
            run.cancelled = True
            run.cancel()

    async def wait(self) -> None:
        jobs = [asyncio.shield(run.job) for run in self._runs.values() if run.job is not None]
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def start(
        self,
        role: str,
        *,
        background: bool,
        tree: SubagentTree,
        limit: int,
        drive: Callable[[], Awaitable[SubagentOutcome]],
        cancel: Callable[[], None],
    ) -> dict[str, Any]:
        if self._closed:
            raise SnowError("turn_cancelled", "This session is closing.")
        run_id = f"sub-{uuid4().hex}"
        run = self._runs[run_id] = _Run(cancel)
        tree.running += 1
        if background:
            self._background.start_subagent(run_id)

        async def execute() -> dict[str, Any]:
            try:
                outcome = SUBAGENT_CANCELLED if run.cancelled else await drive()
            except asyncio.CancelledError:
                outcome = SUBAGENT_CANCELLED
            except SnowError as err:
                outcome = SubagentOutcome("failed", error=(err.code, err.message))
            except Exception:
                outcome = SubagentOutcome(
                    "failed", error=("subagent_failed", "The subagent failed unexpectedly.")
                )
            if run.cancelled:
                outcome = SUBAGENT_CANCELLED
            result = bounded_subagent_result(
                role, run_id, outcome.status, reply=outcome.reply, error=outcome.error, limit=limit
            )
            tree.running -= 1
            del self._runs[run_id]
            if background:
                self._background.finish_subagent(
                    run_id, role, outcome.status, result, deliver=not self._closed
                )
            return result

        run.job = asyncio.create_task(execute())
        if background:
            return {"ok": True, "data": {"role": role, "run_id": run_id, "status": "started"}}
        return await asyncio.shield(run.job)
