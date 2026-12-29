"""Consume interruptible model streams and advance the current agent turn."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from .errors import SnowError
from .model_messages import (
    NeutralMessage,
    StreamDone,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
    neutral_user_message,
    normalize_neutral_message,
)
from .model_transport import _aclose_quietly

#: Module-level sentinel returned instead of an adapter event on cancel;
#: compared by identity only.
CANCELLED = object()
STEER_REQUESTED = object()


async def next_adapter_event(
    cancel: asyncio.Event,
    stream: Any,
    anext_task: asyncio.Future[Any] | None,
    cancel_task: asyncio.Future[Any],
    steer_task: asyncio.Task[None] | None,
) -> tuple[Any, asyncio.Future[Any] | None]:
    """Return the event or interruption sentinel and any unread stream task."""
    loop = asyncio.get_running_loop()
    if cancel.is_set():
        return CANCELLED, anext_task
    if anext_task is None and steer_task is not None and steer_task.done():
        return STEER_REQUESTED, None
    if anext_task is None:
        anext_task = loop.create_task(stream.__anext__())
    waiters = {anext_task, cancel_task}
    if steer_task is not None:
        waiters.add(steer_task)
    done, _pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    if cancel_task in done:
        return CANCELLED, anext_task
    if anext_task in done:
        return anext_task.result(), None
    return STEER_REQUESTED, anext_task


async def shutdown_request(
    stream: Any,
    anext_task: asyncio.Future[Any] | None,
    cancel_task: asyncio.Future[Any],
    steer_task: asyncio.Task[None],
) -> None:
    """Await any pending __anext__ before closing the stream."""
    tasks = [task for task in (anext_task, cancel_task, steer_task) if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await _aclose_quietly(stream)


_CONTINUE = (
    "The previous response reached the output limit. Continue from where you stopped. "
    "Do not apologize, recap, or repeat completed work. Keep reasoning brief. "
    "Split the remaining work into smaller tasks and use smaller tool calls."
)
_EMPTY_RESPONSE = (
    "The previous response reached the output limit before producing any answer text "
    "or tool call. Its reasoning is not in this context. Take the next concrete step "
    "immediately with a tool call or a brief answer."
)
_MAX_CONTINUATIONS = 2


def _limited_calls(
    message: NeutralMessage, calls: list[ToolCall | ToolCallInvalid],
) -> tuple[NeutralMessage, list[ToolCall | ToolCallInvalid]]:
    """Pair incomplete calls with feedback without replaying partial argument JSON."""
    by_id = {call.call_id: call for call in calls}
    paired: list[ToolCall | ToolCallInvalid] = []
    parts = []
    for part in message.parts:
        if isinstance(part, ToolCallPart):
            call = by_id.pop(part.call_id, None)
            if not part.call_id or not part.name:
                # A fragment without an identity cannot have a protocol tool result.
                continue
            if (
                not isinstance(call, ToolCall) or call.name != part.name
                or part.arguments is None or call.arguments != part.arguments
            ):
                call = ToolCallInvalid(part.call_id, part.name, "", truncated=True)
                part = replace(part, arguments=None, raw_args="{}")
            paired.append(call)
        parts.append(part)
    return replace(message, parts=tuple(parts)), paired


def continued_reply(history: Sequence[NeutralMessage], tail: str) -> str:
    """Join consecutive answer fragments since the last tool or user boundary."""
    if not history or history[-1].role != "assistant":
        return tail
    start = len(history) - 1
    while start > 0 and history[start - 1].role == "assistant":
        start -= 1
    return "".join(m.display_text() for m in history[start:-1]) + tail


@dataclass(frozen=True)
class ResponseContinuation:
    """State at a paired request boundary, including a possible quota pause."""

    consecutive: int = 0
    needs_prompt: bool = False
    empty_response: bool = False

    def __post_init__(self) -> None:
        if type(self.consecutive) is not int or not 0 <= self.consecutive <= _MAX_CONTINUATIONS:
            raise ValueError("Invalid output limit count")
        if type(self.needs_prompt) is not bool or (self.needs_prompt and not self.consecutive):
            raise ValueError("Invalid continuation prompt state")
        if type(self.empty_response) is not bool or (self.empty_response and not self.needs_prompt):
            raise ValueError("Invalid empty response state")

    def history(self, history: list[NeutralMessage]) -> list[NeutralMessage]:
        if not self.needs_prompt:
            return history
        prompt = _EMPTY_RESPONSE if self.empty_response else _CONTINUE
        if self.consecutive == _MAX_CONTINUATIONS:
            prompt += " This is the last continuation."
            if not self.empty_response:
                prompt += " Give the next concrete step immediately."
        return [*history, neutral_user_message(prompt)]

    def finish(
        self, message: Any, done: StreamDone, text: str,
        calls: list[ToolCall | ToolCallInvalid], model_id: str,
    ) -> tuple[ResponseContinuation, list[NeutralMessage], str, list[ToolCall | ToolCallInvalid]]:
        """Return next state, messages, visible text and calls safe to pair."""
        if message is None:
            raise SnowError(
                "model_stream_interrupted",
                f"The response stream of model {model_id!r} ended"
                " without a complete assistant message.",
                ("Retry the task; if it persists, switch models.",),
            )
        response = normalize_neutral_message(message)
        # Some endpoints supply text only in the final snapshot.
        if not text.strip():
            text = response[-1].display_text()
        if done.output_limited:
            if self.consecutive >= _MAX_CONTINUATIONS:
                raise SnowError(
                    "model_response_truncated",
                    "The model reached the output limit in three consecutive responses.",
                    ("Lower the reasoning effort, split the task, or use a model with a larger "
                     "output limit.",),
                    details=done.diagnostics(),
                )
            response[-1], calls = _limited_calls(response[-1], calls)
            if not calls and not text.strip():
                response = []
            state = ResponseContinuation(
                self.consecutive + 1, needs_prompt=not calls, empty_response=not response,
            )
            return state, response, text, calls
        if calls or text.strip():
            return ResponseContinuation(), response, text, calls
        raise SnowError(
            "model_empty_response",
            "The model returned no answer or tool call.",
            ("Check the stop reason and retry the task or switch models.",),
            details=done.diagnostics(),
        )
