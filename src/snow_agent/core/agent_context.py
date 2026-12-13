"""Prepare one protocol-neutral model request without changing session history."""

from __future__ import annotations

import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .agent_plan import PLAN_MODE_DIRECTIVE
from .agent_tool_text import tool_result_text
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
    system_prompt: str | None, primer: str | None, *, plan_mode: bool
) -> tuple[NeutralMessage, ...]:
    """Combine the dynamic directives into at most one history-head message."""
    if plan_mode:
        primer = f"{primer}\n\n{PLAN_MODE_DIRECTIVE}" if primer else PLAN_MODE_DIRECTIVE
    if system_prompt:
        text = f"{system_prompt}\n\n{primer}" if primer else system_prompt
        return (NeutralMessage("system", (TextPart(text),)),)
    return (neutral_user_message(primer),) if primer else ()


def _json_tokens(value: Any) -> int:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        # A protocol that ignores an opaque block can still send the request.
        return 0
    return estimate_text_tokens(text)


def _part_tokens(part: NeutralPart) -> int:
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
            text = tool_result_text(part.name, part.content)
        except (TypeError, ValueError, RecursionError):
            # Leave errors from malformed stored envelopes to the adapter.
            text = part.content
        return estimate_text_tokens(part.call_id) + estimate_text_tokens(text)
    return 0


def _cut_points(conversation: Sequence[NeutralMessage]) -> tuple[int, ...]:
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
) -> PreparedRequest:
    """Estimate this full request, including its primer and current tool set."""
    messages = tuple(history)
    schemas = deepcopy(tuple(tools))
    message_tokens = sum(
        MESSAGE_OVERHEAD_TOKENS + sum(_part_tokens(part) for part in message.parts)
        for message in messages
    )
    return PreparedRequest(
        messages=messages,
        tools=schemas,
        primer_count=primer_count,
        budget=RequestBudget(
            message_tokens,
            sum(_json_tokens(tool) for tool in schemas),
            context_window,
            reserved_tokens,
        ),
        cut_points=_cut_points(messages[primer_count:]),
    )
