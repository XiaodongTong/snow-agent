"""Concurrent execution of one assistant message's ordered tool calls.

Calls run concurrently with no concurrency cap. Only calls sharing a
normalized file target (Write/Edit against Read/Write/Edit on the same file),
exclusive session-state tools (interactive prompts, EnterWorktree, TaskStop),
duplicate call IDs, or effects behind an unauthorized write wait for earlier
calls. Results are always paired in original call order.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_events import ToolCallStarted
from .agent_plan import INTERACTIVE_TOOLS
from .agent_request_metrics import RequestTimer
from .agent_tool_cancel import stop_requested
from .agent_tool_params import canonical_arguments
from .agent_tool_results import bounded_tool_result
from .agent_tool_schemas import HISTORY_SCHEMAS
from .agent_worktree import ENTER_WORKTREE_TOOL
from .model_messages import ToolCall, ToolCallInvalid
from .platform_fs import path_key

_EXCLUSIVE = INTERACTIVE_TOOLS | frozenset({ENTER_WORKTREE_TOOL, "TaskStop"})
_FILE_TOOLS = frozenset({"Read", "Write", "Edit"})
_EFFECTS = frozenset({"Write", "Edit", "Bash", "Subagent"})
_HOLD = frozenset({"project_instructions_changed", "project_instructions_unavailable"})
Call = ToolCall | ToolCallInvalid


def _is_exclusive(call: Call) -> bool:
    return isinstance(call, ToolCall) and call.name in _EXCLUSIVE


def _resolve_target(call: Call, workspace_root: Path | None) -> Path | None:
    if not isinstance(call, ToolCall) or call.name not in _FILE_TOOLS:
        return None
    if not isinstance(call.arguments, dict):
        return None
    args, _ = canonical_arguments(call.name, call.arguments)
    raw = args.get("file_path")
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    given = Path(raw)
    if given.is_absolute():
        return given
    return workspace_root / given if workspace_root is not None else given


def _file_access(call: Call, workspace_root: Path | None) -> tuple[str, str] | None:
    target = _resolve_target(call, workspace_root)
    if target is None:
        return None
    try:
        key = path_key(target)
    except OSError:
        key = os.path.normcase(os.path.abspath(target))
    mode = "read" if isinstance(call, ToolCall) and call.name == "Read" else "write"
    return mode, key


def _file_conflicts(
    earlier: tuple[str, str] | None, current: tuple[str, str] | None
) -> bool:
    if earlier is None or current is None or earlier[1] != current[1]:
        return False
    return earlier[0] == "write" or current[0] == "write"


def _needs_effects_gate(call: Call, project: Any, workspace_root: Path | None) -> bool:
    if project is None or not isinstance(call, ToolCall) or call.name not in ("Write", "Edit"):
        return False
    authorize = getattr(project, "authorize", None)
    if not callable(authorize):
        return False
    target = _resolve_target(call, workspace_root)
    if target is None:
        return False
    blocked = authorize(target)
    return blocked is not None and blocked[0] in _HOLD


def _set_result(future: asyncio.Future[Completed | None], value: Completed | None) -> None:
    if not future.done():
        future.set_result(value)


def _set_exception(future: asyncio.Future[Completed | None], exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


def _spawn_thread(
    loop: asyncio.AbstractEventLoop, fn: Callable[[], Completed | None]
) -> asyncio.Future[Completed | None]:
    """Run one synchronous tool call on its own thread so executor size never caps concurrency."""
    future: asyncio.Future[Completed | None] = loop.create_future()
    ctx = copy_context()

    def target() -> None:
        try:
            result = ctx.run(fn)
        except BaseException as exc:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_set_exception, future, exc)
        else:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_set_result, future, result)

    threading.Thread(target=target, daemon=True).start()
    return future


def _not_executed(code: str) -> dict[str, Any]:
    if code == "worktree_switched":
        message = (
            "Not executed. The session switched into an isolated git worktree"
            " earlier in this batch. The next request will include the updated"
            " workspace primer and project instructions; decide and re-issue"
            " any needed reads or edits there."
        )
    elif code == "worktree_rejected":
        message = (
            "Not executed. Entering a git worktree was not approved earlier in"
            " this batch, so workspace-changing actions were skipped. Ask the"
            " user how to proceed before making edits."
        )
    else:
        message = (
            "Not executed. An earlier call in this batch needs project"
            " instructions that this request did not include, so nothing"
            " was changed. The next request will include them; decide this"
            " action again."
        )
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
        },
    }


@dataclass(frozen=True)
class Completed:
    index: int
    result: dict[str, Any]
    display: dict[str, Any] | None
    start: int
    end: int


def execute_tool_call(
    tools: Any, call: Call, view: Any, max_bytes: int,
    *, record_write: Callable[[object], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Execute one call and consume display metadata on the same worker thread."""
    display = None
    if isinstance(call, ToolCall):
        try:
            if view and call.name in HISTORY_SCHEMAS and tools.allows(call.name):
                result = view.execute(call.name, call.arguments)
            else:
                result = tools.execute(call.name, call.arguments)
        except Exception:  # Never send exception text or discard sibling results.
            result = {
                "ok": False,
                "error": {"code": "tool_execution_failed", "message": "Tool execution failed."},
            }
        if call.name in ("Write", "Edit"):
            # Record the successful tool result even when the response sent
            # to the model will be clipped or cancellation suppresses delivery.
            if record_write is not None and result.get("ok"):
                record_write(result.get("data"))
            take_display = getattr(tools, "take_last_display", None)
            if callable(take_display):
                display = take_display()
    elif call.truncated:
        result = {
            "ok": False,
            "error": {
                "code": "tool_arguments_truncated",
                "message": "Not executed. The output limit cut off the tool arguments. "
                "Split this operation into smaller tool calls with complete JSON arguments. "
                "Do not repeat successful calls.",
            },
        }
    else:
        result = {
            "ok": False,
            "error": {
                "code": "invalid_params",
                "message": "Tool arguments were not valid JSON;"
                " resend the call with a JSON object.",
            },
        }
    return bounded_tool_result(result, max_bytes, tool=call.name), display


def _started_event(call: Call) -> ToolCallStarted:
    if isinstance(call, ToolCall):
        return ToolCallStarted(call.name, call.call_id, arguments=call.arguments)
    return ToolCallStarted(call.name, call.call_id, raw_args=call.raw_args)


async def run_batch(
    calls: Sequence[Call],
    *,
    execute: Callable[[Call], tuple[dict, dict | None]],
    subagent: Callable[[dict], Coroutine[Any, Any, dict]] | None,
    cancelled: asyncio.Event,
    interrupt: Callable[[], None],
    project: Any = None,
    workspace_root: Path | None = None,
) -> AsyncIterator[ToolCallStarted | Completed]:
    """Run all non-conflicting calls concurrently with no concurrency cap.

    Per-file conflicts (Write/Edit against any Read/Write/Edit on the same
    normalized path), exclusive session-state tools, duplicate call IDs, and
    effects after an unauthorized write serialize in original call order. The
    consumer closes this iterator even when abandoned at a yielded event, and
    orders results by index independently of completion order.
    """
    loop = asyncio.get_running_loop()
    root = workspace_root
    if root is None and project is not None:
        proj_root = getattr(project, "root", None)
        if isinstance(proj_root, Path):
            root = proj_root
    pending: list[int] = list(range(len(calls)))
    running: dict[asyncio.Future[Completed | None], int] = {}
    stop = asyncio.create_task(cancelled.wait())

    def worker(index: int) -> Completed | None:
        stop_requested.set(cancelled.is_set)
        state = project.begin_access(index) if project is not None else None
        try:
            if cancelled.is_set():
                return None
            start = RequestTimer.now()
            result, display = execute(calls[index])
            return Completed(index, result, display, start, RequestTimer.now())
        finally:
            if state is not None:
                project.end_access(state)

    async def child(index: int, args: dict) -> Completed | None:
        assert subagent is not None
        if cancelled.is_set():
            return None
        start = RequestTimer.now()
        result = await subagent(args)
        return Completed(index, result, None, start, RequestTimer.now())

    accesses: dict[int, tuple[str, str] | None] = {}
    gates: dict[int, bool] = {}

    def access_of(index: int) -> tuple[str, str] | None:
        if index not in accesses:
            accesses[index] = _file_access(calls[index], root)
        return accesses[index]

    def gate_of(index: int) -> bool:
        if index not in gates:
            gates[index] = _needs_effects_gate(calls[index], project, root)
        return gates[index]

    try:
        hold_all: tuple[int, str] | None = None
        hold_effects: tuple[int, str] | None = None
        while pending or running:
            running_indices = set(running.values())
            running_exclusive = any(_is_exclusive(calls[i]) for i in running_indices)
            running_call_ids = {calls[i].call_id for i in running_indices}
            accesses.clear()
            gates.clear()

            if not running_exclusive:
                for idx in list(pending):
                    if cancelled.is_set():
                        return
                    call = calls[idx]
                    skip_code: str | None = None
                    if hold_all is not None and idx > hold_all[0]:
                        skip_code = hold_all[1]
                    elif (
                        hold_effects is not None
                        and idx > hold_effects[0]
                        and isinstance(call, ToolCall)
                        and call.name in _EFFECTS
                    ):
                        skip_code = hold_effects[1]
                    if skip_code is not None:
                        pending.remove(idx)
                        yield _started_event(call)
                        if isinstance(call, ToolCall) and project is not None:
                            project.skip_call(call.name, call.arguments)
                        now = RequestTimer.now()
                        yield Completed(idx, _not_executed(skip_code), None, now, now)
                        continue

                    if _is_exclusive(call):
                        if running or idx != pending[0]:
                            break
                        pending.remove(idx)
                        yield _started_event(call)
                        if cancelled.is_set():
                            return
                        future = _spawn_thread(loop, lambda i=idx: worker(i))
                        running[future] = idx
                        running_indices.add(idx)
                        running_call_ids.add(call.call_id)
                        break

                    if call.call_id in running_call_ids:
                        continue
                    earlier = [i for i in running_indices if i < idx] + [
                        i for i in pending if i < idx
                    ]
                    if (
                        isinstance(call, ToolCall)
                        and call.name in _EFFECTS
                        and any(gate_of(i) for i in earlier)
                    ):
                        continue
                    curr_access = access_of(idx)
                    if curr_access is not None and (
                        any(_file_conflicts(access_of(i), curr_access) for i in earlier)
                        or any(_file_conflicts(access_of(i), curr_access) for i in running_indices)
                    ):
                        continue

                    pending.remove(idx)
                    yield _started_event(call)
                    if cancelled.is_set():
                        return
                    if subagent and isinstance(call, ToolCall) and call.name == "Subagent":
                        future = loop.create_task(child(idx, call.arguments))
                    else:
                        future = _spawn_thread(loop, lambda i=idx: worker(i))
                    running[future] = idx
                    running_indices.add(idx)
                    running_call_ids.add(call.call_id)

            if not running:
                continue
            done, _ = await asyncio.wait((*running, stop), return_when=asyncio.FIRST_COMPLETED)
            for future in tuple(running):
                if cancelled.is_set():
                    return
                if future in done:
                    running.pop(future)
                    completed = future.result()
                    if completed is not None:
                        res = completed.result
                        if isinstance(res, dict):
                            done_call = calls[completed.index]
                            if (
                                isinstance(done_call, ToolCall)
                                and done_call.name == ENTER_WORKTREE_TOOL
                            ):
                                data = res.get("data")
                                status = data.get("status") if isinstance(data, dict) else None
                                if res.get("ok") is True and status == "entered":
                                    if hold_all is None or completed.index < hold_all[0]:
                                        hold_all = (completed.index, "worktree_switched")
                                else:
                                    if hold_effects is None or completed.index < hold_effects[0]:
                                        hold_effects = (completed.index, "worktree_rejected")
                            else:
                                error = res.get("error")
                                code = error.get("code") if isinstance(error, dict) else None
                                if code in _HOLD:
                                    if hold_effects is None or completed.index < hold_effects[0]:
                                        hold_effects = (completed.index, code)
                        yield completed
    finally:
        stop.cancel()
        if running:
            # Signal running tools and join their worker threads / subagent
            # tasks before another turn can reuse the toolset.
            interrupt()
        await asyncio.gather(stop, *running, return_exceptions=True)
