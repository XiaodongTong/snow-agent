"""Bounded execution of one assistant message's ordered tool calls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any

from .agent_events import ToolCallStarted
from .agent_plan import READ_ONLY_TOOLS
from .agent_request_metrics import RequestTimer
from .agent_tool_cancel import stop_requested
from .agent_tool_results import bounded_tool_result
from .agent_tool_schemas import HISTORY_SCHEMAS
from .agent_worktree import ENTER_WORKTREE_TOOL
from .model_messages import ToolCall, ToolCallInvalid

MAX_PARALLEL_TOOLS = 4
_PARALLEL = READ_ONLY_TOOLS.union(HISTORY_SCHEMAS)
_EFFECTS = frozenset({"Write", "Edit", "Bash", "Subagent"})
_HOLD = frozenset({"project_instructions_changed", "project_instructions_unavailable"})
Call = ToolCall | ToolCallInvalid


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


async def run_batch(
    calls: Sequence[Call],
    *,
    execute: Callable[[Call], tuple[dict, dict | None]],
    subagent: Callable[[dict], Coroutine[Any, Any, dict]] | None,
    cancelled: asyncio.Event,
    interrupt: Callable[[], None],
    project: Any = None,
) -> AsyncIterator[ToolCallStarted | Completed]:
    """Admit only a runnable prefix. Never queue the rest on the executor.

    The consumer closes this iterator even when abandoned at a yielded event.
    Only it touches history, ordering results by index independently of when
    the UI receives completion events.
    """
    loop = asyncio.get_running_loop()
    running: dict[asyncio.Future[Completed | None], str] = {}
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

    try:
        cursor = 0
        hold_all: str | None = None
        hold_effects: str | None = None
        while cursor < len(calls) or running:
            while cursor < len(calls) and len(running) < MAX_PARALLEL_TOOLS:
                if cancelled.is_set():
                    return
                call = calls[cursor]
                skip_code = (
                    hold_all
                    if hold_all is not None
                    else (
                        hold_effects
                        if (hold_effects and isinstance(call, ToolCall) and call.name in _EFFECTS)
                        else None
                    )
                )
                if skip_code is not None:
                    if isinstance(call, ToolCall):
                        yield ToolCallStarted(call.name, call.call_id, arguments=call.arguments)
                        if project is not None:
                            project.skip_call(call.name, call.arguments)
                    else:
                        yield ToolCallStarted(call.name, call.call_id, raw_args=call.raw_args)
                    now = RequestTimer.now()
                    yield Completed(cursor, _not_executed(skip_code), None, now, now)
                    cursor += 1
                    continue
                parallel = isinstance(call, ToolCall) and call.name in _PARALLEL
                if running and (not parallel or call.call_id in running.values()):
                    break
                if isinstance(call, ToolCall):
                    yield ToolCallStarted(call.name, call.call_id, arguments=call.arguments)
                else:
                    yield ToolCallStarted(call.name, call.call_id, raw_args=call.raw_args)
                if cancelled.is_set():
                    return
                if subagent and isinstance(call, ToolCall) and call.name == "Subagent":
                    future = loop.create_task(child(cursor, call.arguments))
                else:
                    future = loop.run_in_executor(None, copy_context().run, worker, cursor)
                running[future] = call.call_id
                cursor += 1
                if not parallel:
                    break

            if not running:
                continue
            done, _ = await asyncio.wait((*running, stop), return_when=asyncio.FIRST_COMPLETED)
            for future in tuple(running):
                if cancelled.is_set():
                    return
                if future in done:
                    del running[future]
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
                                    hold_all = "worktree_switched"
                                else:
                                    hold_effects = "worktree_rejected"
                            else:
                                error = res.get("error")
                                code = error.get("code") if isinstance(error, dict) else None
                                if code in _HOLD:
                                    hold_effects = code
                        yield completed
    finally:
        stop.cancel()
        if running:
            # Cancelling executor futures detaches their threads. Signal the
            # actual tools and join them before another turn can reuse them.
            interrupt()
        await asyncio.gather(stop, *running, return_exceptions=True)
