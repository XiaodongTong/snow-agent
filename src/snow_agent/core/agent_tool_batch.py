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
from .agent_tool_schemas import HISTORY_SCHEMAS
from .model_messages import ToolCall, ToolCallInvalid

MAX_PARALLEL_TOOLS = 4
_PARALLEL = READ_ONLY_TOOLS.union(HISTORY_SCHEMAS)
Call = ToolCall | ToolCallInvalid


@dataclass(frozen=True)
class Completed:
    index: int
    result: dict[str, Any]
    display: dict[str, Any] | None
    start: int
    end: int


async def run_batch(
    calls: Sequence[Call],
    *,
    execute: Callable[[Call], tuple[dict, dict | None]],
    subagent: Callable[[dict], Coroutine[Any, Any, dict]] | None,
    cancelled: asyncio.Event,
    interrupt: Callable[[], None],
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
        if cancelled.is_set():
            return None
        start = RequestTimer.now()
        result, display = execute(calls[index])
        return Completed(index, result, display, start, RequestTimer.now())

    async def child(index: int, args: dict) -> Completed | None:
        assert subagent is not None
        if cancelled.is_set():
            return None
        start = RequestTimer.now()
        result = await subagent(args)
        return Completed(index, result, None, start, RequestTimer.now())

    try:
        cursor = 0
        while cursor < len(calls) or running:
            while cursor < len(calls) and len(running) < MAX_PARALLEL_TOOLS:
                if cancelled.is_set():
                    return
                call = calls[cursor]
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

            done, _ = await asyncio.wait((*running, stop), return_when=asyncio.FIRST_COMPLETED)
            for future in tuple(running):
                if cancelled.is_set():
                    return
                if future in done:
                    del running[future]
                    completed = future.result()
                    if completed is not None:
                        yield completed
    finally:
        stop.cancel()
        if running:
            # Cancelling executor futures detaches their threads. Signal the
            # actual tools and join them before another turn can reuse them.
            interrupt()
        await asyncio.gather(stop, *running, return_exceptions=True)
