"""Anthropic Messages history encoding and stream parsing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from .agent_images import ImagePart
from .agent_models import ThinkingChoice
from .agent_usage import TokenUsage, extract_anthropic_usage
from .errors import SnowError
from .logutil import log_event
from .model_adapter_base import ModelAdapter
from .model_messages import (
    AssistantDone,
    NeutralMessage,
    NeutralPart,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    StreamDone,
    TextDelta,
    TextPart,
    ThinkingDelta,
    ThinkingEnded,
    ThinkingPart,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
    ToolResultPart,
    history_has_tool_images,
    normalize_neutral_message,
)
from .model_thinking import translate_thinking_params
from .model_transport import (
    _aclose_quietly,
    _anthropic_sdk_client,
    _map_provider_error,
    _resolve_headers,
    _stream_ended,
)

#: ``max_tokens`` sent with every Anthropic Messages request; the parameter
#: is required by the API and no per-entry override exists in models.yaml.
ANTHROPIC_MAX_TOKENS = 32768


class AnthropicModelAdapter(ModelAdapter):
    """Anthropic Messages adapter over the official ``anthropic`` SDK.

    Uses :class:`anthropic.AsyncAnthropic` for HTTP transport and SSE
    decoding, and :func:`anthropic.lib.streaming._messages.accumulate_event`
    for content block assembly:

    - ``thinking`` blocks (with ``signature``) and ``redacted_thinking``
      blocks (with encrypted ``data``) are assembled and preserved verbatim
      in the neutral history and replayed on subsequent Anthropic turns;
    - ``text`` blocks surface as :class:`TextDelta` events;
    - ``tool_use`` blocks surface as :class:`ToolCall` (or
      :class:`ToolCallInvalid` when argument JSON is malformed).

    Consecutive neutral tool-result items are coalesced into one Anthropic
    ``user`` message of ``tool_result`` blocks in call order, and a neutral
    ``user`` text message following tool results or another user message (a
    mid-turn steer injection) extends that same ``user`` message after its
    ``tool_result`` blocks — the API requires strict user/assistant
    alternation with every ``tool_result`` before the text blocks.
    """

    wire_api = "messages"

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        neutral: list[NeutralMessage] = []
        for item in history:
            neutral.extend(normalize_neutral_message(item))

        out: list[dict[str, Any]] = []
        for msg in neutral:
            if msg.role == "user":
                blocks = [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": p.media_type, "data": p.data},
                    }
                    if isinstance(p, ImagePart)
                    else {"type": "text", "text": p.text}
                    for p in msg.parts
                    if isinstance(p, ImagePart) or (isinstance(p, TextPart) and p.text.strip())
                ]
                blocks = blocks or [{"type": "text", "text": ""}]
                previous = out[-1] if out else None
                if (
                    isinstance(previous, dict)
                    and previous.get("role") == "user"
                    and isinstance(previous.get("content"), list)
                ):
                    # Steer text right after tool results (or after another
                    # user message) joins the same user turn: the API forbids
                    # consecutive user messages and requires tool_result
                    # blocks before text blocks.
                    previous["content"].extend(blocks)
                else:
                    out.append({"role": "user", "content": blocks})
            elif msg.role == "assistant":
                blocks = []
                same_source = msg.reasoning_source == self._reasoning_source
                for p in msg.parts:
                    if isinstance(p, ThinkingPart):
                        # Anthropic requires a valid signature on replayed thinking blocks;
                        # unsigned thinking traces from other protocols are omitted on wire.
                        if same_source and p.signature:
                            blocks.append(
                                {
                                    "type": "thinking",
                                    "thinking": p.thinking,
                                    "signature": p.signature,
                                }
                            )
                    elif same_source and isinstance(p, RedactedThinkingPart):
                        blocks.append({"type": "redacted_thinking", "data": p.data})
                    elif same_source and isinstance(p, OpaqueReasoningPart):
                        if p.protocol in (None, "anthropic"):
                            blocks.append(dict(p.data))
                    elif isinstance(p, TextPart):
                        if p.text:
                            blocks.append({"type": "text", "text": p.text})
                    elif isinstance(p, ToolCallPart):
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": p.call_id,
                                "name": p.name,
                                "input": (p.arguments if isinstance(p.arguments, dict) else {}),
                            }
                        )
                out.append(
                    {
                        "role": "assistant",
                        "content": blocks or [{"type": "text", "text": ""}],
                    }
                )
            elif msg.role == "tool":
                result_blocks = []
                for p in msg.parts:
                    if not isinstance(p, ToolResultPart):
                        continue
                    text = self.tool_result_content(p)
                    if p.images:
                        content: Any = [
                            {"type": "text", "text": text},
                            *(
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": img.media_type,
                                        "data": img.data,
                                    },
                                }
                                for img in p.images
                            ),
                        ]
                    else:
                        content = text
                    result_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": p.call_id,
                            "content": content,
                            **({"is_error": True} if self.tool_result_failed(p) else {}),
                        }
                    )
                if not result_blocks:
                    continue
                if (
                    out
                    and out[-1].get("role") == "user"
                    and isinstance(out[-1].get("content"), list)
                    and out[-1]["content"]
                    and out[-1]["content"][0].get("type") == "tool_result"
                ):
                    out[-1]["content"].extend(result_blocks)
                else:
                    out.append({"role": "user", "content": result_blocks})
        return out

    async def _stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: Sequence[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ThinkingEnded | ToolCall | ToolCallInvalid
        | AssistantDone | StreamDone
    ]:
        from anthropic.lib.streaming._messages import accumulate_event
        from anthropic.types.parsed_message import ParsedMessage

        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "messages": self.encode_history(history),
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "stream": True,
        }
        system = [
            part.text
            for item in history
            for message in normalize_neutral_message(item)
            if message.role == "system"
            for part in message.parts
            if isinstance(part, TextPart)
        ]
        if system:
            request_kwargs["system"] = "\n\n".join(system)
        tool_schemas = _anthropic_tools(tools)
        if tool_schemas:
            request_kwargs["tools"] = tool_schemas
        translated = translate_thinking_params(self._entry, tool_schemas or (), thinking)
        extra_body = dict(translated)
        thinking_body = extra_body.pop("thinking", None)
        if thinking_body is not None:
            request_kwargs["thinking"] = thinking_body
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        extra_headers = _resolve_headers(self._entry, api_key, self._session_id)
        if extra_headers:
            request_kwargs["extra_headers"] = extra_headers

        wire_api = self.wire_api
        log_event(
            "agent_model_request", protocol="anthropic",
            provider=self._entry.provider, wire_api=wire_api,
        )
        client = _anthropic_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        snapshot: Any = None
        start_usage: Any = None
        delta_usage: Any = None
        stop_reason = None
        captured_usage: TokenUsage | None = None
        json_bufs: dict[int, bytes] = {}
        started_indices: set[int] = set()
        raw_tool_json: dict[int, str] = {}
        invalid_tool_indices: set[int] = set()
        closed_tools: set[int] = set()
        try:
            sdk_stream = await client.messages.create(**request_kwargs)
            finished = False
            async for event in sdk_stream:
                event_type = getattr(event, "type", None)
                if event_type == "message_start":
                    snapshot = accumulate_event(
                        event=event,
                        current_snapshot=snapshot,
                        json_bufs=json_bufs,
                    )
                    if getattr(snapshot, "content", None) is None:
                        snapshot.content = []
                    message = getattr(event, "message", None)
                    if message is not None:
                        start_usage = getattr(message, "usage", None) or start_usage
                elif event_type == "content_block_start":
                    if snapshot is None:
                        snapshot = ParsedMessage.construct(role="assistant", content=[])
                    elif getattr(snapshot, "content", None) is None:
                        snapshot.content = []
                    snapshot = accumulate_event(
                        event=event,
                        current_snapshot=snapshot,
                        json_bufs=json_bufs,
                    )
                    started_indices.add(event.index)
                    if getattr(event.content_block, "type", None) == "tool_use":
                        raw_tool_json[event.index] = ""
                elif event_type == "content_block_delta":
                    if (
                        snapshot is None
                        or event.index not in started_indices
                        or event.index >= len(snapshot.content)
                    ):
                        continue
                    delta = event.delta
                    delta_type = getattr(delta, "type", None)
                    if delta_type == "text_delta":
                        text = getattr(delta, "text", None)
                        snapshot = accumulate_event(
                            event=event,
                            current_snapshot=snapshot,
                            json_bufs=json_bufs,
                        )
                        if isinstance(text, str) and text:
                            yield TextDelta(text)
                    elif delta_type == "thinking_delta":
                        thinking = getattr(delta, "thinking", None)
                        # accumulate_event keeps assembling the thinking block
                        # (text and later signature) exactly as before; the
                        # yield only mirrors the delta for display.
                        snapshot = accumulate_event(
                            event=event,
                            current_snapshot=snapshot,
                            json_bufs=json_bufs,
                        )
                        if isinstance(thinking, str) and thinking:
                            yield ThinkingDelta(thinking)
                    elif delta_type == "input_json_delta":
                        partial = getattr(delta, "partial_json", None)
                        if isinstance(partial, str):
                            raw_tool_json[event.index] = (
                                raw_tool_json.get(event.index, "") + partial
                            )
                        try:
                            snapshot = accumulate_event(
                                event=event,
                                current_snapshot=snapshot,
                                json_bufs=json_bufs,
                            )
                        except ValueError:
                            # Invalid partial JSON is finalized as ToolCallInvalid
                            # on content_block_stop instead of aborting the stream.
                            pass
                    elif delta_type == "signature_delta":
                        prev_sig = getattr(snapshot.content[event.index], "signature", None) or ""
                        snapshot = accumulate_event(
                            event=event,
                            current_snapshot=snapshot,
                            json_bufs=json_bufs,
                        )
                        piece = getattr(delta, "signature", None)
                        if prev_sig and isinstance(piece, str):
                            snapshot.content[event.index].signature = prev_sig + piece
                    else:
                        snapshot = accumulate_event(
                            event=event,
                            current_snapshot=snapshot,
                            json_bufs=json_bufs,
                        )
                elif event_type == "content_block_stop":
                    if (
                        snapshot is None
                        or event.index not in started_indices
                        or event.index >= len(snapshot.content)
                    ):
                        continue
                    snapshot = accumulate_event(
                        event=event,
                        current_snapshot=snapshot,
                        json_bufs=json_bufs,
                    )
                    block = snapshot.content[event.index]
                    if getattr(block, "type", None) == "thinking":
                        yield ThinkingEnded()
                    elif getattr(block, "type", None) == "tool_use":
                        closed_tools.add(event.index)
                        raw = raw_tool_json.get(event.index, "")
                        try:
                            arguments = (
                                json.loads(raw) if raw.strip() else getattr(block, "input", {})
                            )
                        except (ValueError, RecursionError):
                            arguments = None
                        if not isinstance(arguments, dict):
                            invalid_tool_indices.add(event.index)
                            block.input = {}
                            yield ToolCallInvalid(
                                call_id=str(getattr(block, "id", "") or ""),
                                name=str(getattr(block, "name", "") or ""),
                                raw_args=raw,
                            )
                        else:
                            block.input = arguments
                            yield ToolCall(
                                call_id=str(getattr(block, "id", "") or ""),
                                name=str(getattr(block, "name", "") or ""),
                                arguments=arguments,
                            )
                elif event_type == "message_delta":
                    delta = getattr(event, "delta", None)
                    stop_reason = getattr(delta, "stop_reason", None) or stop_reason
                    delta_usage = getattr(event, "usage", None) or delta_usage
                    if snapshot is not None and getattr(snapshot, "usage", None) is not None:
                        try:
                            snapshot = accumulate_event(
                                event=event,
                                current_snapshot=snapshot,
                                json_bufs=json_bufs,
                            )
                        except Exception:  # noqa: BLE001
                            pass
                elif event_type == "message_stop":
                    finished = True
            if not finished:
                raise _stream_ended(self._entry, wire_api, sdk_stream)
        except SnowError:
            raise
        except (GeneratorExit, asyncio.CancelledError):
            raise
        except Exception as err:  # noqa: BLE001 - mapped to SnowError below
            phase = "create_stream" if sdk_stream is None else "read_stream"
            mapped = _map_provider_error(
                self._entry, err, wire_api=wire_api, phase=phase, stream=sdk_stream
            )
            if (
                mapped.code == "model_request_failed"
                and mapped.details.get("status_code") in (400, 413, 422)
                and history_has_tool_images(history)
            ):
                mapped.next_steps = (
                    "This request includes images. Check the image size and count limits"
                    " or switch to a model that accepts image input.",
                )
            raise mapped from err
        finally:
            if sdk_stream is not None:
                await _aclose_quietly(sdk_stream)
            await _aclose_quietly(client)

        stop_reason = stop_reason or getattr(snapshot, "stop_reason", None)
        if stop_reason == "max_tokens":
            # The SDK can expose a partially parsed object before block_stop.
            # Do not let that object or an empty start placeholder authorize a call.
            for index, raw in raw_tool_json.items():
                if index not in closed_tools or (
                    not raw.strip() and not getattr(snapshot.content[index], "input", None)
                ):
                    invalid_tool_indices.add(index)
        neutral_parts = _anthropic_snapshot_to_parts(snapshot, raw_tool_json, invalid_tool_indices)
        captured_usage = extract_anthropic_usage(
            start_usage,
            delta_usage,
            getattr(snapshot, "usage", None),
        )
        yield AssistantDone(self._assistant_message(neutral_parts))
        yield StreamDone(usage=captured_usage, stop_reason=stop_reason)


def _anthropic_snapshot_to_parts(
    snapshot: Any,
    raw_tool_json: Mapping[int, str],
    invalid_tool_indices: set[int],
) -> tuple[NeutralPart, ...]:
    """Convert assembled SDK content blocks into neutral message parts."""
    if snapshot is None or not getattr(snapshot, "content", None):
        return ()
    parts: list[NeutralPart] = []
    for index, block in enumerate(snapshot.content):
        btype = getattr(block, "type", None)
        if btype == "thinking":
            sig = getattr(block, "signature", None)
            parts.append(
                ThinkingPart(
                    thinking=str(getattr(block, "thinking", "") or ""),
                    signature=sig if isinstance(sig, str) and sig else None,
                )
            )
        elif btype == "redacted_thinking":
            parts.append(RedactedThinkingPart(data=str(getattr(block, "data", "") or "")))
        elif btype == "text":
            parts.append(TextPart(text=str(getattr(block, "text", "") or "")))
        elif btype == "tool_use":
            inp = getattr(block, "input", None)
            valid_args = (
                dict(inp)
                if isinstance(inp, Mapping) and index not in invalid_tool_indices
                else None
            )
            raw = raw_tool_json.get(index, "")
            if not raw and valid_args is not None:
                raw = json.dumps(valid_args)
            parts.append(
                ToolCallPart(
                    call_id=str(getattr(block, "id", "") or ""),
                    name=str(getattr(block, "name", "") or ""),
                    arguments=valid_args,
                    raw_args=raw,
                )
            )
        else:
            to_dict = getattr(block, "to_dict", None)
            payload = (
                to_dict()
                if callable(to_dict)
                else (dict(block) if isinstance(block, Mapping) else {})
            )
            if payload:
                parts.append(OpaqueReasoningPart(data=payload, protocol="anthropic"))
    return tuple(parts)


def _anthropic_tools(tools: Sequence[dict]) -> list[dict[str, Any]] | None:
    """Convert flat tool schemas to Anthropic ``input_schema`` tool dicts."""
    converted = [
        {
            "name": tool["name"],
            "description": tool["description"],
            "input_schema": tool["parameters"],
        }
        for tool in tools
    ]
    return converted or None
