"""Recoverable turn deltas. An in-flight call never enters a saved request unpaired."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from .agent_background import BackgroundCommandManager, format_background_notification
from .agent_images import ImagePart
from .agent_recovery import PendingRequest
from .model_messages import (
    NeutralMessage,
    TextPart,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
    neutral_tool_results,
    neutral_user_message,
)

SaveUnfinished = Callable[[PendingRequest, str, str | None], None]
_RESUME = neutral_user_message(
    "Continue the interrupted turn from the saved work. Reuse the tool results above "
    "without repeating completed actions. Follow any additional user instructions."
)


def resume_view(history: list[NeutralMessage], boundary: int) -> list[NeutralMessage]:
    """Keep the continuation hint out of history and before any new instructions."""
    return [*history[:boundary], _RESUME, *history[boundary:]]


def reclaim_delivery(
    manager: BackgroundCommandManager, turn_token: object, pending: PendingRequest,
) -> None:
    """Reclaim the failed turn's initial delivery if it is still queued on this host."""
    if not any(
        msg.role == "user" and msg.progress and msg.progress.deliveries
        and msg.display_text() == pending.user_text for msg in pending.messages
    ):
        return
    item = manager.peek_next_delivery()
    if item is not None and format_background_notification(item) == pending.user_text:
        # The event loop is the queue's only consumer. Claim it again so
        # another cancellation requeues it and a successful retry consumes it.
        manager.pop_next_delivery()
        manager.claim_deliveries(turn_token, (item,))


def rollback_inputs(
    delta: tuple[NeutralMessage, ...], keep: int,
) -> tuple[NeutralMessage, ...]:
    """Drop this attempt's steers and redeliverable notifications, never prior inputs."""
    retained = list(delta[:keep])
    for index, msg in enumerate(delta[keep:], keep):
        if msg.role == "user":
            continue
        # Progress references original indices. The next attempt rebuilds
        # transient progress from the remaining paired messages.
        if index != len(retained) and msg.progress is not None:
            msg = replace(msg, progress=None)
        retained.append(msg)
    return tuple(retained)


@dataclass
class OpenStep:
    """Partial output until the loop has a complete, paired response in history."""

    text: list[str] = field(default_factory=list)
    calls: list[ToolCall | ToolCallInvalid] = field(default_factory=list)
    completed: dict[int, dict[str, Any]] = field(default_factory=dict)
    images: dict[int, tuple[ImagePart, ...]] = field(default_factory=dict)

    def paired(self, delta: tuple[NeutralMessage, ...]) -> tuple[NeutralMessage, ...]:
        """Keep streamed text and completed siblings of interrupted calls in call order."""
        if self.text:
            return (*delta, NeutralMessage("assistant", (TextPart("".join(self.text)),)))
        if not self.calls or delta[-1].role != "assistant":
            return delta
        assistant = delta[-1]
        calls = iter(enumerate(self.calls))
        parts = []
        results = []
        for part in assistant.parts:
            if isinstance(part, ToolCallPart):
                index, call = next(calls)
                if index not in self.completed:
                    continue
                results.extend(neutral_tool_results(
                    [call], [self.completed[index]], [self.images.get(id(call), ())],
                ))
            parts.append(part)
        if not parts:
            return delta[:-1]
        return (*delta[:-1], replace(assistant, parts=tuple(parts)), *results)
