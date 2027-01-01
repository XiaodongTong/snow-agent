"""Protocol-neutral conversation messages and stream events."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .agent_images import ImagePart, images_of
from .agent_progress_state import ProgressSnapshot
from .agent_tool_results import result_json


@dataclass(frozen=True)
class TokenUsage:
    """Protocol-neutral token usage of one model request or an accumulated total.

    ``input_tokens`` is the normalized total input (cache reads and writes
    included, per provider semantics); ``provider_reported`` marks that at
    least one core field came from a provider response rather than zeros.
    Defined beside :class:`StreamDone` (the event that carries it) so the
    message layer never depends on the usage tracker above it.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    provider_reported: bool = False


@dataclass(frozen=True)
class RequestMetrics:
    request_no: int
    model_ms: int
    tool_batch_ms: int
    tool_call_count: int
    tool_error_count: int
    estimated_input_tokens: int
    first_event_ms: int | None = None
    context_window: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None


@dataclass(frozen=True)
class TextDelta:
    """One incremental chunk of assistant answer text."""

    text: str


@dataclass(frozen=True)
class ThinkingDelta:
    """One incremental chunk of model reasoning, streamed beside the answer.

    Display-only event: the accumulated reasoning is separately assembled
    into the assistant message's :class:`ThinkingPart` (and signature /
    redacted blocks), so the reply text and the neutral history are never
    extended by these deltas.
    """

    text: str


@dataclass(frozen=True)
class ThinkingEnded:
    """The provider finished a reasoning segment before the next visible output."""


@dataclass(frozen=True)
class ToolCall:
    """One complete tool call; ``arguments`` is already JSON-parsed."""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolCallInvalid:
    """A tool call with invalid or incomplete arguments. Never executed."""

    call_id: str
    name: str
    raw_args: str
    truncated: bool = False


@dataclass(frozen=True)
class AssistantDone:
    """The neutral assistant message to append to session history."""

    message: Any


@dataclass(frozen=True)
class StreamDone:
    """The model finished this response.

    ``usage`` carries the normalized token usage the provider reported for
    this request, or ``None`` when it reported none (callers fall back to a
    history estimate).
    """

    usage: TokenUsage | None = None
    # Anthropic stop_reason, Chat finish_reason, or Responses incomplete reason.
    stop_reason: str | None = None
    status: str | None = None

    @property
    def output_limited(self) -> bool:
        if self.status is not None:
            return self.status == "incomplete" and self.stop_reason == "max_output_tokens"
        return self.stop_reason in ("max_tokens", "length")

    def diagnostics(self) -> dict[str, Any]:
        """Only known identifiers can leave the stream as logs or error details."""
        reason = self.stop_reason
        if reason not in (
            "end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal",
            "model_context_window_exceeded", "stop", "length", "tool_calls", "function_call",
            "content_filter", "max_output_tokens", "completed", "incomplete", "max_messages",
            "steered", "reasoning_deadline_exceeded", "schema_enforcement_failed",
        ):
            reason = "unknown"
        fields: dict[str, Any] = {
            "stop_reason": reason,
            "output_tokens": self.usage.output_tokens if self.usage else None,
        }
        if self.usage and self.usage.reasoning_tokens is not None:
            fields["reasoning_tokens"] = self.usage.reasoning_tokens
        if self.status is not None:
            fields["status"] = (
                self.status if self.status in ("completed", "incomplete") else "unknown"
            )
        return fields


# ---- neutral conversation history ---------------------------------------------


@dataclass(frozen=True)
class TextPart:
    """Plain text content part in a user or assistant turn."""

    text: str
    type: str = "text"
    phase: str | None = None


@dataclass(frozen=True)
class ThinkingPart:
    """Model reasoning trace with an optional cryptographic signature."""

    thinking: str
    signature: str | None = None
    type: str = "thinking"


@dataclass(frozen=True)
class RedactedThinkingPart:
    """Encrypted / redacted reasoning block preserved verbatim across turns."""

    data: str
    type: str = "redacted_thinking"


@dataclass(frozen=True)
class OpaqueReasoningPart:
    """Protocol-specific opaque reasoning payload preserved in neutral history."""

    data: Mapping[str, Any]
    protocol: str | None = None
    type: str = "opaque_reasoning"


@dataclass(frozen=True)
class ToolCallPart:
    """One tool invocation requested by the assistant."""

    call_id: str
    name: str
    arguments: dict[str, Any] | None
    raw_args: str
    type: str = "tool_call"


@dataclass(frozen=True)
class ToolResultPart:
    """One tool execution result paired with a prior :class:`ToolCallPart`."""

    call_id: str
    name: str
    content: str
    type: str = "tool_result"
    request_text: str | None = None
    images: tuple[ImagePart, ...] = ()


NeutralPart = (
    TextPart
    | ImagePart
    | ThinkingPart
    | RedactedThinkingPart
    | OpaqueReasoningPart
    | ToolCallPart
    | ToolResultPart
)


@dataclass(frozen=True)
class NeutralMessage(Mapping[str, Any]):
    """Protocol-neutral conversation turn item.

    ``role`` is ``"system"``, ``"user"``, ``"assistant"`` or ``"tool"``; ``parts`` holds
    the ordered content parts of the message. Implements :class:`Mapping`
    so callers or test doubles inspecting ``role`` / ``content`` /
    ``tool_calls`` / ``tool_call_id`` as a dictionary can read them
    directly while protocol adapters consume ``parts``.
    """

    role: str
    parts: tuple[NeutralPart, ...]
    # Private wire provenance. Missing on older rows and untrusted imported messages.
    reasoning_source: str | None = None
    # Local diagnostics never participate in the wire mapping or message equality.
    request_metrics: RequestMetrics | None = field(default=None, compare=False, repr=False)
    progress: ProgressSnapshot | None = field(default=None, compare=False, repr=False)

    def display_text(self) -> str:
        return "".join(
            p.label if isinstance(p, ImagePart) else p.text
            for p in self.parts if isinstance(p, (TextPart, ImagePart))
        )

    def _as_dict(self) -> dict[str, Any]:
        if self.role in ("system", "user"):
            text = self.display_text()
            return {"role": self.role, "content": text, "parts": self.parts}
        if self.role == "tool":
            first = next(
                (p for p in self.parts if isinstance(p, ToolResultPart)),
                ToolResultPart(call_id="", name="", content=""),
            )
            return {
                "role": "tool",
                "tool_call_id": first.call_id,
                "content": first.content if first.request_text is None else first.request_text,
                "parts": self.parts,
            }
        text = "".join(p.text for p in self.parts if isinstance(p, TextPart))
        calls = [
            {
                "id": p.call_id,
                "type": "function",
                "function": {"name": p.name, "arguments": p.raw_args},
            }
            for p in self.parts
            if isinstance(p, ToolCallPart)
        ]
        out: dict[str, Any] = {
            "role": "assistant",
            "content": text if text else None,
            "parts": self.parts,
        }
        if calls:
            out["tool_calls"] = calls
        return out

    def __getitem__(self, key: str) -> Any:
        return self._as_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._as_dict())

    def __len__(self) -> int:
        return len(self._as_dict())


def neutral_user_message(text: str) -> NeutralMessage:
    """Build a neutral user message holding ``text``."""
    parts: list[NeutralPart] = []
    cursor = 0
    for span in images_of(text):
        if span.start > cursor:
            parts.append(TextPart(text[cursor:span.start]))
        parts.append(span.image)
        cursor = span.end
    if cursor < len(text) or not parts:
        parts.append(TextPart(text[cursor:]))
    return NeutralMessage(role="user", parts=tuple(parts))


def neutral_tool_results(
    calls: Sequence[ToolCall | ToolCallInvalid],
    results: Sequence[dict[str, Any]],
    images: Sequence[Sequence[ImagePart]] | None = None,
) -> list[NeutralMessage]:
    """Build one neutral tool-result message per call in call order.

    Each result is stored as its envelope text, serialized the same way the
    size limits measure it (:func:`~snow_agent.core.agent_tool_results.result_json`).
    Optional per-call ``images`` attach multimodal :class:`ImagePart` values
    without embedding raw base64 inside ``content``.
    """
    image_lists = (
        tuple(() for _ in calls)
        if images is None
        else tuple(tuple(group) for group in images)
    )
    return [
        NeutralMessage(
            role="tool",
            parts=(
                ToolResultPart(
                    call_id=call.call_id,
                    name=call.name,
                    content=result_json(result),
                    images=call_images,
                ),
            ),
        )
        for call, result, call_images in zip(calls, results, image_lists, strict=True)
    ]


def history_has_tool_images(history: Sequence[NeutralMessage | Mapping[str, Any]]) -> bool:
    """Whether any tool result in ``history`` carries attached images."""
    return any(
        isinstance(part, ToolResultPart) and bool(part.images)
        for message in history
        for part in (
            message.parts
            if isinstance(message, NeutralMessage)
            else (message.get("parts", ()) if isinstance(message, Mapping) else ())
        )
    )


def _anthropic_tool_result_part(block: Mapping[str, Any]) -> ToolResultPart:
    raw_content = block.get("content", "")
    images: list[ImagePart] = []
    if isinstance(raw_content, list):
        texts: list[str] = []
        for item in raw_content:
            if not isinstance(item, Mapping):
                continue
            itype = item.get("type")
            if itype == "text":
                texts.append(str(item.get("text", "")))
            elif itype == "image":
                source = item.get("source")
                if (
                    isinstance(source, Mapping)
                    and source.get("type") == "base64"
                    and source.get("media_type") in ("image/png", "image/jpeg")
                    and isinstance(source.get("data"), str)
                ):
                    try:
                        images.append(
                            ImagePart(len(images) + 1, source["data"], source["media_type"])
                        )
                    except ValueError:
                        pass
        content = "\n".join(texts)
    else:
        content = str(raw_content)
    return ToolResultPart(
        call_id=str(block.get("tool_use_id", "")),
        name=str(block.get("name", "")),
        content=content,
        images=tuple(images),
    )


def chat_reasoning_details(value: Any) -> list[OpaqueReasoningPart]:
    """Keep ordered Chat Completions detail blocks opaque, including signatures."""
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        return []
    return [OpaqueReasoningPart(item, protocol="chat_completions") for item in value]


def normalize_neutral_message(item: Any) -> list[NeutralMessage]:
    """Convert a neutral message or protocol-native dict into neutral messages.

    Anthropic batches multiple ``tool_result`` blocks inside one ``user``
    message; decoding splits them into one ``role="tool"``
    :class:`NeutralMessage` per tool result so neutral history has a single
    canonical granularity across protocols.
    """
    if isinstance(item, NeutralMessage):
        return [item]
    if not isinstance(item, Mapping):
        raise TypeError(f"Unsupported history message type: {type(item).__name__}")
    parts_field = item.get("parts")
    if isinstance(parts_field, tuple) and all(
        isinstance(
            p,
            (
                TextPart,
                ImagePart,
                ThinkingPart,
                RedactedThinkingPart,
                OpaqueReasoningPart,
                ToolCallPart,
                ToolResultPart,
            ),
        )
        for p in parts_field
    ):
        return [NeutralMessage(role=str(item.get("role", "assistant")), parts=parts_field)]

    role = str(item.get("role", ""))
    if role == "tool":
        return [
            NeutralMessage(
                role="tool",
                parts=(
                    ToolResultPart(
                        call_id=str(item.get("tool_call_id", "")),
                        name=str(item.get("name", "")),
                        content=str(item.get("content", "")),
                    ),
                ),
            )
        ]
    content = item.get("content")
    if role == "system":
        return [NeutralMessage("system", (TextPart(str(content or "")),))]
    if role == "user":
        if isinstance(content, str):
            return [neutral_user_message(content)]
        if isinstance(content, list):
            tool_blocks = [
                block
                for block in content
                if isinstance(block, Mapping) and block.get("type") == "tool_result"
            ]
            if tool_blocks:
                return [
                    NeutralMessage(
                        role="tool",
                        parts=(_anthropic_tool_result_part(block),),
                    )
                    for block in tool_blocks
                ]
            text_parts = tuple(
                TextPart(text=str(block.get("text", "")))
                for block in content
                if isinstance(block, Mapping) and block.get("type") == "text"
            )
            return [NeutralMessage(role="user", parts=text_parts or (TextPart(text=""),))]
        return [neutral_user_message("")]

    # Assistant message (OpenAI dict or Anthropic content block list).
    if isinstance(content, list):
        parts: list[NeutralPart] = []
        for block in content:
            if not isinstance(block, Mapping):
                continue
            btype = block.get("type")
            if btype == "thinking":
                sig = block.get("signature")
                parts.append(
                    ThinkingPart(
                        thinking=str(block.get("thinking", "")),
                        signature=sig if isinstance(sig, str) and sig else None,
                    )
                )
            elif btype == "redacted_thinking":
                parts.append(RedactedThinkingPart(data=str(block.get("data", ""))))
            elif btype == "text":
                parts.append(TextPart(text=str(block.get("text", ""))))
            elif btype == "tool_use":
                raw_input = block.get("input")
                args = dict(raw_input) if isinstance(raw_input, Mapping) else {}
                parts.append(
                    ToolCallPart(
                        call_id=str(block.get("id", "")),
                        name=str(block.get("name", "")),
                        arguments=args,
                        raw_args=json.dumps(args),
                    )
                )
            elif btype:
                parts.append(OpaqueReasoningPart(data=dict(block), protocol="anthropic"))
        return [NeutralMessage(role="assistant", parts=tuple(parts))]

    parts = []
    reasoning_content = item.get("reasoning_content")
    if isinstance(reasoning_content, str) and reasoning_content:
        parts.append(ThinkingPart(thinking=reasoning_content, signature=None))
    parts.extend(chat_reasoning_details(item.get("reasoning_details")))
    if isinstance(content, str) and content:
        parts.append(TextPart(text=content))
    for tc in item.get("tool_calls") or ():
        if not isinstance(tc, Mapping):
            continue
        fn = tc.get("function")
        fn = fn if isinstance(fn, Mapping) else {}
        raw_args = str(fn.get("arguments", ""))
        try:
            parsed = json.loads(raw_args) if raw_args.strip() else {}
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            parsed = None
        parts.append(
            ToolCallPart(
                call_id=str(tc.get("id", "")),
                name=str(fn.get("name", "")),
                arguments=parsed,
                raw_args=raw_args,
            )
        )
    return [NeutralMessage(role="assistant", parts=tuple(parts))]
