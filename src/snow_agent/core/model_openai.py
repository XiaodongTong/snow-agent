"""OpenAI Chat Completions history encoding and stream parsing."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from .agent_images import ImagePart
from .agent_models import ThinkingChoice
from .agent_usage import TokenUsage, extract_openai_usage
from .errors import SnowError
from .logutil import log_event
from .model_adapter_base import ModelAdapter
from .model_messages import (
    AssistantDone,
    NeutralMessage,
    NeutralPart,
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
    _context_rejected,
    _field,
    _is_opencode_gateway,
    _map_provider_error,
    _openai_sdk_client,
    _resolve_headers,
    _stream_ended,
)
from .provider_catalog import cached_endpoint_model


class OpenAIModelAdapter(ModelAdapter):
    """OpenAI Chat Completions adapter over the official ``openai`` SDK.

    The SDK client posts to ``<base_url>/chat/completions`` with the
    configured model id. Neutral history is encoded to OpenAI chat messages
    on each request: user text becomes ``role="user"``, assistant text and
    tool calls become ``role="assistant"``, and tool results become
    ``role="tool"`` messages with
    ``tool_call_id``. Thinking intensities translate via
    :func:`translate_thinking_params`.
    """

    wire_api = "chat_completions"

    @cached_property
    def _replays_reasoning_content(self) -> bool:
        entry = self._entry
        model = cached_endpoint_model(entry.provider, entry.base_url, entry.model)
        if model is not None and model.interleaved_field is not None:
            # Never let the catalog choose arbitrary assistant message keys.
            return model.interleaved_field == "reasoning_content"
        # Known DeepSeek routes also work before setup has cached a catalog.
        if not re.fullmatch(r"deepseek-(?:v4(?:[.]\d+)?-[\w.-]+|flash|reasoner)", entry.model):
            return False
        return (
            entry.base_url.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
            or _is_opencode_gateway(entry.base_url)
        )

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]], *, with_tools: bool = True
    ) -> list[dict[str, Any]]:
        neutral: list[NeutralMessage] = []
        for item in history:
            neutral.extend(normalize_neutral_message(item))

        out: list[dict[str, Any]] = []
        pending_tool_images: list[tuple[ToolResultPart, ImagePart]] = []

        def flush_tool_images() -> None:
            if not pending_tool_images:
                return
            content: list[dict[str, Any]] = []
            for part, image in pending_tool_images:
                caption = f"Image {image.label} from {part.name} tool result ({part.call_id}):"
                content.append({"type": "text", "text": caption})
                content.append({"type": "image_url", "image_url": {"url": image.data_url}})
            out.append({"role": "user", "content": content})
            pending_tool_images.clear()

        for msg in neutral:
            if msg.role != "tool":
                flush_tool_images()
            if msg.role == "user" and any(isinstance(p, ImagePart) for p in msg.parts):
                content = [
                    {"type": "image_url", "image_url": {"url": p.data_url}}
                    if isinstance(p, ImagePart)
                    else {"type": "text", "text": p.text}
                    for p in msg.parts if isinstance(p, (ImagePart, TextPart))
                ]
                out.append({"role": "user", "content": content})
                continue
            if msg.role in ("system", "user"):
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                out.append({"role": msg.role, "content": text})
            elif msg.role == "assistant":
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                calls = [
                    {
                        "id": p.call_id,
                        "type": "function",
                        "function": {"name": p.name, "arguments": p.raw_args},
                    }
                    for p in msg.parts
                    if isinstance(p, ToolCallPart)
                ]
                wire: dict[str, Any] = {
                    "role": "assistant",
                    "content": (text or None) if calls else text,
                }
                if calls:
                    wire["tool_calls"] = calls
                if (
                    with_tools
                    and msg.reasoning_source == self._reasoning_source
                    and self._replays_reasoning_content
                ):
                    reasoning = "".join(
                        p.thinking for p in msg.parts
                        if isinstance(p, ThinkingPart) and p.signature is None
                    )
                    if reasoning:
                        wire["reasoning_content"] = reasoning
                out.append(wire)
            elif msg.role == "tool":
                for p in msg.parts:
                    if isinstance(p, ToolResultPart):
                        out.append(
                            {
                                "role": "tool",
                                "tool_call_id": p.call_id,
                                "content": self.tool_result_content(p),
                            }
                        )
                        for image in p.images:
                            pending_tool_images.append((p, image))
        flush_tool_images()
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
        tool_schemas = _openai_tools(tools)
        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "messages": self.encode_history(history, with_tools=bool(tool_schemas)),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tool_schemas:
            request_kwargs["tools"] = tool_schemas
        translated = translate_thinking_params(self._entry, tool_schemas, thinking)
        extra_body = dict(translated)
        effort = extra_body.pop("reasoning_effort", None)
        if effort is not None:
            request_kwargs["reasoning_effort"] = effort
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        extra_headers = _resolve_headers(self._entry, api_key, self._session_id)
        if extra_headers:
            request_kwargs["extra_headers"] = extra_headers
        wire_api = self.wire_api
        log_event(
            "agent_model_request", protocol="openai",
            provider=self._entry.provider, wire_api=wire_api,
        )
        aggregator = _OpenAICallAggregator()
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        in_reasoning = False
        client = _openai_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        captured_usage: TokenUsage | None = None
        try:
            sdk_stream = await _create_stream(client, request_kwargs, self._entry.provider)
            finish_reason = None
            async for chunk in sdk_stream:
                # The usage frame arrives as a final chunk with empty choices;
                # extract it before the choices check, never drop it.
                raw_usage = getattr(chunk, "usage", None)
                if raw_usage is not None:
                    captured_usage = extract_openai_usage(raw_usage)
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                delta = getattr(choice, "delta", None)
                reasoning_chunk = (
                    getattr(delta, "reasoning_content", None) if delta is not None else None
                )
                if isinstance(reasoning_chunk, str) and reasoning_chunk:
                    reasoning_parts.append(reasoning_chunk)
                    # Display-only: the ThinkingPart below is assembled from
                    # reasoning_parts, so the reply text stays separate.
                    in_reasoning = True
                    yield ThinkingDelta(reasoning_chunk)
                content = getattr(delta, "content", None) if delta is not None else None
                if isinstance(content, str) and content:
                    text_parts.append(content)
                    in_reasoning = False
                    yield TextDelta(content)
                finish_reason = getattr(choice, "finish_reason", None) or finish_reason
                fragments = getattr(delta, "tool_calls", None) if delta is not None else None
                # Tool arguments can stream for a long time before a complete call.
                if in_reasoning and (fragments or finish_reason):
                    in_reasoning = False
                    yield ThinkingEnded()
                for fragment in fragments or ():
                    aggregator.add(fragment)
            if not finish_reason:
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

        neutral_parts: list[NeutralPart] = []
        if reasoning_parts:
            neutral_parts.append(ThinkingPart(thinking="".join(reasoning_parts), signature=None))
        joined_text = "".join(text_parts)
        if joined_text:
            neutral_parts.append(TextPart(text=joined_text))
        calls = aggregator.finish()
        parsed_events: list[ToolCall | ToolCallInvalid] = []
        for call in calls:
            event = _parsed_call_event(
                call, incomplete=finish_reason == "length" and not call.raw_args.strip()
            )
            parsed_events.append(event)
            neutral_parts.append(
                ToolCallPart(
                    call_id=call.call_id,
                    name=call.name,
                    arguments=event.arguments if isinstance(event, ToolCall) else None,
                    raw_args=call.raw_args,
                )
            )
        yield AssistantDone(self._assistant_message(neutral_parts))
        for event in parsed_events:
            yield event
        yield StreamDone(usage=captured_usage, stop_reason=finish_reason)


async def _create_stream(client: Any, request_kwargs: dict[str, Any], provider: str) -> Any:
    """Create the chat stream, falling back once without ``stream_options``.

    Compat gateways that reject ``stream_options`` with a 400/422 naming the
    field get exactly one retry without it (usage then stays unreported);
    every other error propagates untouched.
    """
    try:
        return await client.chat.completions.create(**request_kwargs)
    except Exception as err:  # noqa: BLE001 - narrowed below
        if not _is_stream_options_rejection(err):
            raise
    log_event("openai_stream_options_fallback", provider=provider)
    retried = dict(request_kwargs)
    retried.pop("stream_options", None)
    return await client.chat.completions.create(**retried)


def _is_stream_options_rejection(err: Exception) -> bool:
    """Whether ``err`` is a 400/422 that names ``stream_options``."""
    status = getattr(err, "status_code", None)
    if status not in (400, 422) or _context_rejected(getattr(err, "body", None)):
        return False
    return "stream_options" in str(err).lower()


@dataclass
class _AggregatedCall:
    """One in-flight OpenAI tool call assembled from streaming fragments."""

    index: int
    call_id: str = ""
    name: str = ""
    raw_args: str = ""


class _OpenAICallAggregator:
    """Aggregates streamed ``tool_calls`` deltas by call index."""

    def __init__(self) -> None:
        self._calls: dict[int, _AggregatedCall] = {}

    def add(self, fragment: Any) -> None:
        index = _field(fragment, "index")
        index = 0 if index is None else int(index)
        call = self._calls.setdefault(index, _AggregatedCall(index=index))
        call_id = _field(fragment, "id")
        if isinstance(call_id, str) and call_id and not call.call_id:
            call.call_id = call_id
        function = _field(fragment, "function") or {}
        name = _field(function, "name")
        if isinstance(name, str) and name and not call.name:
            call.name = name
        arguments = _field(function, "arguments")
        if isinstance(arguments, str):
            call.raw_args += arguments

    def finish(self) -> list[_AggregatedCall]:
        """Complete calls in index order; empty ids get index-derived ones."""
        out: list[_AggregatedCall] = []
        for index in sorted(self._calls):
            call = self._calls[index]
            if not call.call_id:
                call.call_id = f"call_{index}"
            out.append(call)
        return out


def _openai_tools(tools: Sequence[dict]) -> list[dict[str, Any]]:
    """Convert flat tool schemas to Chat Completions ``function`` wrappers."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
        }
        for tool in tools
    ]


def _parsed_call_event(
    call: _AggregatedCall, *, incomplete: bool = False,
) -> ToolCall | ToolCallInvalid:
    """Parse aggregated arguments; unparseable JSON yields the invalid event."""
    if incomplete:
        return ToolCallInvalid(call.call_id, call.name, call.raw_args, truncated=True)
    try:
        arguments = json.loads(call.raw_args) if call.raw_args.strip() else {}
    except (ValueError, RecursionError):
        return ToolCallInvalid(call_id=call.call_id, name=call.name, raw_args=call.raw_args)
    if not isinstance(arguments, dict):
        return ToolCallInvalid(call_id=call.call_id, name=call.name, raw_args=call.raw_args)
    return ToolCall(call_id=call.call_id, name=call.name, arguments=arguments)
