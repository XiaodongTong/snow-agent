"""Limits, model selection and lifecycle for an in-process subagent tree."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .agent_background import (
    BackgroundCommandManager,
    BackgroundDelivery,
    derive_subagent_title,
    format_background_notification,
)
from .agent_events import TurnCancelled, TurnFailed, TurnFinished
from .agent_models import ModelEntry, ThinkingChoice, load_models_config, thinking_choices
from .agent_subagent_roles import SubagentRole
from .agent_tool_results import bounded_subagent_result
from .agent_worktree import (
    EnsuredWorktree,
    default_worktree_branch,
    ensure_worktree,
    inspect_worktree,
    remove_worktree,
)
from .errors import SnowError

MAX_SUBAGENT_DEPTH = 1
MAX_CONCURRENT_SUBAGENTS = 4
MAX_SUBAGENT_CHANGED_FILES = 20
_BRANCH_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def new_subagent_run_id() -> str:
    """Allocate one unique subagent run identifier."""
    return f"sub-{uuid4().hex}"


@dataclass(frozen=True)
class SubagentOutcome:
    status: Literal["completed", "failed", "cancelled"]
    reply: str = ""
    error: tuple[str, str] | None = None
    worktree: dict[str, Any] | None = None


SUBAGENT_CANCELLED = SubagentOutcome(
    "cancelled", error=("turn_cancelled", "The subagent was cancelled.")
)


def prepare_subagent_worktree(
    parent_cwd: Path,
    *,
    role: SubagentRole,
    run_id: str,
    config_dir: Path | None = None,
) -> EnsuredWorktree:
    """Create a fresh isolated git worktree for one ``isolation: worktree`` subagent run."""
    short_id = run_id.removeprefix("sub-")[:8] or uuid4().hex[:8]
    wt_name = f"sub-{short_id}"
    role_slug = _BRANCH_SLUG_RE.sub("-", role.id).strip(".-") or "role"
    branch = default_worktree_branch(short_id, owner_kind="subagent", role_id=role_slug)
    return ensure_worktree(
        parent_cwd,
        wt_name,
        branch=branch,
        config_dir=config_dir,
        owner_kind="subagent",
        owner_id=run_id,
    )


def finalize_subagent_worktree(
    ensured: EnsuredWorktree,
    *,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """Clean an unchanged subagent worktree, or preserve and report dirty/ahead changes."""
    ctx = ensured.context
    report: dict[str, Any] = {
        "isolated": True, "cleaned": False, "name": ctx.name,
        "path": str(ctx.worktree_path), "branch": ctx.branch, "base_commit": ctx.base_commit,
        "dirty": True, "ahead_commits": 0, "changed_files": [],
    }
    try:
        status = inspect_worktree(ensured.meta, config_dir=config_dir)
        report.update(
            dirty=status.dirty, ahead_commits=status.ahead_commits,
            changed_files=list(status.changed_files[:MAX_SUBAGENT_CHANGED_FILES]),
        )
        if not status.dirty and not status.ahead_commits:
            remove_worktree(
                ctx.origin_repo_root, ctx.name, force=True, delete_branch=True,
                config_dir=config_dir,
            )
            return {"isolated": True, "cleaned": True}
    except SnowError as err:
        report["cleanup_error"] = err.message
    return report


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


def parse_subagent_args(params: dict[str, Any]) -> tuple[str, str, str, bool]:
    if not isinstance(params, dict) or set(params) - {"role", "task", "title", "background"}:
        raise SnowError(
            "invalid_params", "Subagent expects role, task and optional title or background."
        )
    role = params.get("role")
    task = params.get("task")
    raw_title = params.get("title")
    background = params.get("background", False)
    for name, value in (("role", role), ("task", task)):
        if not isinstance(value, str) or not value.strip():
            raise SnowError("invalid_params", f"'{name}' must be a non-empty string.")
    if "title" in params and raw_title is not None:
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise SnowError("invalid_params", "'title' must be a non-empty string.")
    if not isinstance(background, bool):
        raise SnowError("invalid_params", "'background' must be a boolean.")
    return role, task, derive_subagent_title(raw_title, task), background


async def run_subagent_to_completion(
    child: Any,
    task: str,
    api_key: str,
    *,
    worktree: EnsuredWorktree | None = None,
    config_dir: Path | None = None,
) -> SubagentOutcome:
    """Run a private initial turn and settle all of its background continuations."""
    notifications: tuple[BackgroundDelivery, ...] = ()
    outcome: SubagentOutcome | None = None
    wt_report: dict[str, Any] | None = None
    try:
        while True:
            terminal: TurnFinished | TurnFailed | TurnCancelled | None = None
            async for event in child.run_turn(
                task, api_key, initial_notifications=notifications
            ):
                if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
                    terminal = event
            if isinstance(terminal, TurnFailed):
                outcome = SubagentOutcome("failed", error=(terminal.code, terminal.message))
                break
            if isinstance(terminal, TurnCancelled):
                outcome = SUBAGENT_CANCELLED
                break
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
                outcome = SUBAGENT_CANCELLED
                break
            if delivery is None:
                outcome = SubagentOutcome("completed", reply=terminal.reply)
                break
            task = format_background_notification(delivery)
            notifications = (delivery,)
    except asyncio.CancelledError:
        outcome = SUBAGENT_CANCELLED
    except SnowError as err:
        outcome = SubagentOutcome("failed", error=(err.code, err.message))
    except Exception:
        outcome = SubagentOutcome(
            "failed", error=("subagent_failed", "The subagent failed unexpectedly.")
        )
    finally:
        await child.close_subagents()
        await asyncio.to_thread(child.terminate_all_background, reset=True)
        if worktree is not None:
            wt_report = await asyncio.to_thread(
                finalize_subagent_worktree, worktree, config_dir=config_dir
            )
    assert outcome is not None
    return replace(outcome, worktree=wt_report) if wt_report is not None else outcome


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
    def closed(self) -> bool:
        return self._closed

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
        run_id: str | None = None,
        title: str = "",
        on_skip_cleanup: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise SnowError("turn_cancelled", "This session is closing.")
        effective_run_id = run_id if run_id is not None else new_subagent_run_id()
        display_id = self._background.allocate_subagent_display_id()
        started_at = time.monotonic()
        run = self._runs[effective_run_id] = _Run(cancel)
        tree.running += 1
        if background:
            self._background.start_subagent(
                effective_run_id,
                role=role,
                title=title,
                display_id=display_id,
                started_at=started_at,
            )

        async def execute() -> dict[str, Any]:
            try:
                if run.cancelled:
                    wt = (
                        await asyncio.to_thread(on_skip_cleanup)
                        if on_skip_cleanup is not None
                        else None
                    )
                    outcome = replace(SUBAGENT_CANCELLED, worktree=wt)
                else:
                    outcome = await drive()
            except asyncio.CancelledError:
                outcome = SUBAGENT_CANCELLED
            except SnowError as err:
                outcome = SubagentOutcome("failed", error=(err.code, err.message))
            except Exception:
                outcome = SubagentOutcome(
                    "failed", error=("subagent_failed", "The subagent failed unexpectedly.")
                )
            if run.cancelled:
                outcome = replace(SUBAGENT_CANCELLED, worktree=outcome.worktree)
            duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
            result = bounded_subagent_result(
                role,
                effective_run_id,
                outcome.status,
                display_id=display_id,
                title=title,
                duration_ms=duration_ms,
                reply=outcome.reply,
                error=outcome.error,
                worktree=outcome.worktree,
                limit=limit,
            )
            tree.running -= 1
            del self._runs[effective_run_id]
            if background:
                self._background.finish_subagent(
                    effective_run_id,
                    role,
                    outcome.status,
                    result,
                    deliver=not self._closed,
                    display_id=display_id,
                    title=title,
                    duration_ms=duration_ms,
                )
            return result

        run.job = asyncio.create_task(execute())
        if background:
            data: dict[str, Any] = {
                "role": role,
                "run_id": effective_run_id,
                "display_id": display_id,
                "status": "started",
            }
            if title:
                data["title"] = title
            return {"ok": True, "data": data}
        return await asyncio.shield(run.job)
