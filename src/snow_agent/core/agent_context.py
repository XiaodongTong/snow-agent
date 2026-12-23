"""Prepare one protocol-neutral model request without changing session history."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .agent_images import ImagePart
from .agent_plan import PLAN_MODE_DIRECTIVE
from .agent_tool_text import request_tool_text
from .agent_usage import MESSAGE_OVERHEAD_TOKENS, estimate_text_tokens
from .model_messages import (
    NeutralMessage,
    NeutralPart,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)

TRIGGER_PERCENT = 80
LOCAL_TARGET_PERCENT = 60
TARGET_PERCENT = 50


def reply_reserve(window: int | None) -> int:
    # Rounding the reservation down makes the first integer at or above
    # 80% the inclusive trigger, even for windows not divisible by five.
    return (window or 0) * (100 - TRIGGER_PERCENT) // 100


@dataclass(frozen=True)
class RequestBudget:
    """Input estimates only. Unknown windows give no fit decision."""

    message_tokens: int
    tool_tokens: int
    context_window: int | None
    reserved_tokens: int = 0

    def __post_init__(self) -> None:
        if type(self.reserved_tokens) is not int or self.reserved_tokens < 0:
            raise ValueError("reserved_tokens must be a non-negative integer")

    @property
    def input_tokens(self) -> int:
        return self.message_tokens + self.tool_tokens

    @property
    def input_budget(self) -> int | None:
        if self.context_window is None:
            return None
        return max(0, self.context_window - self.reserved_tokens)

    @property
    def remaining_tokens(self) -> int | None:
        budget = self.input_budget
        return None if budget is None else budget - self.input_tokens

    @property
    def fits(self) -> bool | None:
        if self.context_window is None:
            return None
        # Even zero input cannot fit a reservation larger than the window.
        return self.input_tokens + self.reserved_tokens <= self.context_window


@dataclass(frozen=True)
class PreparedRequest:
    """Ordered adapter inputs and diagnostics for this step only.

    Neutral parts (including parsed arguments and opaque data) are shared
    read-only. Tool schemas may originate in shared registries and are copied.
    """

    messages: tuple[NeutralMessage, ...]
    tools: tuple[dict, ...]
    primer_count: int
    budget: RequestBudget
    cut_points: tuple[int, ...]


def build_primer(
    system_prompt: str | None, primer: str | None, *, plan_mode: bool, rules: str = ""
) -> tuple[NeutralMessage, ...]:
    """Split a stable system instruction from the dynamic user context.

    Plan mode appends its directive to the system text. Workspace, skill and
    rule text stay in a following user message and never enter system.
    """
    system = system_prompt or ""
    if plan_mode:
        system = f"{system}\n\n{PLAN_MODE_DIRECTIVE}" if system else PLAN_MODE_DIRECTIVE
    dynamic = primer or ""
    if rules:
        dynamic = f"{dynamic}\n\n{rules}" if dynamic else rules
    messages: list[NeutralMessage] = []
    if system:
        messages.append(NeutralMessage("system", (TextPart(system),)))
    if dynamic:
        messages.append(neutral_user_message(dynamic))
    return tuple(messages)


def _splice(
    conversation: Sequence[NeutralMessage],
    covered: int,
    replacements: Mapping[int, NeutralMessage] | None,
    insertions: Mapping[int, Sequence[NeutralMessage]],
) -> list[NeutralMessage]:
    """Conversation tail with request-only blocks inserted at batch boundaries."""
    total = len(conversation)
    out: list[NeutralMessage] = []
    for index in range(covered, total):
        out.extend(insertions.get(index, ()))
        message = conversation[index]
        if replacements is not None:
            message = replacements.get(index, message)
        out.append(message)
    out.extend(insertions.get(total, ()))
    return out


def _json_tokens(value: Any) -> int:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        # A protocol that ignores an opaque block can still send the request.
        return 0
    return estimate_text_tokens(text)


def _part_tokens(part: NeutralPart) -> int:
    if isinstance(part, ImagePart):
        return part.estimated_tokens
    # Count reasoning as if replayed, even on protocols that omit some blocks.
    if isinstance(part, TextPart):
        return estimate_text_tokens(part.text)
    if isinstance(part, ThinkingPart):
        return estimate_text_tokens(part.thinking) + estimate_text_tokens(part.signature or "")
    if isinstance(part, RedactedThinkingPart):
        return estimate_text_tokens(part.data)
    if isinstance(part, OpaqueReasoningPart):
        return _json_tokens(dict(part.data))
    if isinstance(part, ToolCallPart):
        arguments = estimate_text_tokens(part.raw_args)
        if not part.raw_args and part.arguments is not None:
            arguments = _json_tokens(part.arguments)
        return estimate_text_tokens(part.call_id) + estimate_text_tokens(part.name) + arguments
    if isinstance(part, ToolResultPart):
        try:
            text = request_tool_text(part)
        except (TypeError, ValueError, RecursionError):
            # Leave errors from malformed stored envelopes to the adapter.
            text = part.content
        image_tokens = sum(image.estimated_tokens for image in part.images)
        return estimate_text_tokens(part.call_id) + estimate_text_tokens(text) + image_tokens
    return 0


def message_tokens(message: NeutralMessage) -> int:
    return MESSAGE_OVERHEAD_TOKENS + sum(_part_tokens(part) for part in message.parts)


def cut_points(conversation: Sequence[NeutralMessage]) -> tuple[int, ...]:
    """Return internal message offsets, rejecting the entire set on ambiguity."""
    cuts = []
    pending: set[str] = set()
    for index, message in enumerate(conversation, 1):
        if message.role == "tool":
            if not message.parts:
                return ()
            for part in message.parts:
                if not isinstance(part, ToolResultPart) or part.call_id not in pending:
                    return ()
                pending.remove(part.call_id)
        else:
            if pending:
                return ()
            # IDs are local to a batch. Adapters can synthesize call_0 again
            # for a later response when the provider supplies no ID.
            for part in message.parts:
                if isinstance(part, ToolResultPart):
                    return ()
                if isinstance(part, ToolCallPart):
                    if message.role != "assistant" or not part.call_id or part.call_id in pending:
                        return ()
                    pending.add(part.call_id)
        if not pending and index < len(conversation):
            cuts.append(index)
    return () if pending else tuple(cuts)


def prepare_request(
    history: Sequence[NeutralMessage],
    tools: Sequence[dict],
    *,
    primer_count: int,
    context_window: int | None,
    reserved_tokens: int = 0,
    covered: int = 0,
    prefix: Sequence[NeutralMessage] = (),
    lead: Sequence[NeutralMessage] = (),
    insertions: Mapping[int, Sequence[NeutralMessage]] | None = None,
    replacements: Mapping[int, NeutralMessage] | None = None,
    count_message: Callable[[NeutralMessage], int] = message_tokens,
) -> PreparedRequest:
    """Estimate this full request, including its primer and current tool set.

    ``lead`` is the startup instruction block, placed after the primer and
    before a summary. ``insertions`` are later directory blocks, keyed by the
    original conversation index they follow. Neither is part of history, and
    cut points stay on the original conversation.
    """
    conversation = history[primer_count:]
    tail = _splice(conversation, covered, replacements, insertions or {})
    messages = (*history[:primer_count], *tuple(lead), *prefix, *tail)
    schemas = deepcopy(tuple(tools))
    return PreparedRequest(
        messages=messages,
        tools=schemas,
        primer_count=primer_count,
        budget=RequestBudget(
            sum(count_message(message) for message in messages),
            sum(_json_tokens(tool) for tool in schemas),
            context_window,
            reserved_tokens,
        ),
        cut_points=cut_points(conversation),
    )
