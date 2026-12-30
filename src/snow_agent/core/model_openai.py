"""OpenAI Chat Completions history encoding and stream parsing."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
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
    OpaqueReasoningPart,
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
    chat_reasoning_details,
    history_has_tool_images,
    normalize_neutral_message,
)
from .model_thinking import translate_thinking_params
from .model_transport import (
    _aclose_quietly,
    _context_rejected,
    _field,
    _map_provider_error,
    _openai_sdk_client,
    _resolve_headers,
    _stream_ended,
)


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
                # Gateways may alias models or enable thinking independently
                # of the catalog. Echo only fields received on this exact route.
                if with_tools and msg.reasoning_source == self._reasoning_source:
                    reasoning = "".join(
                        p.thinking for p in msg.parts
                        if isinstance(p, ThinkingPart) and p.signature is None
                    )
                    if reasoning:
                        wire["reasoning_content"] = reasoning
                    details = [
                        p.data for p in msg.parts
                        if isinstance(p, OpaqueReasoningPart) and p.protocol == self.wire_api
                    ]
                    if details:
                        wire["reasoning_details"] = details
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
        details: list[OpaqueReasoningPart] = []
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
                details.extend(chat_reasoning_details(getattr(delta, "reasoning_details", None)))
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
        neutral_parts.extend(details)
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
    """Retry only before streaming, dropping each rejected extension at most once."""
    kwargs = dict(request_kwargs)
    while True:
        try:
            return await client.chat.completions.create(**kwargs)
        except Exception as err:  # noqa: BLE001 - narrowed below
            body = getattr(err, "body", None)
            if getattr(err, "status_code", None) not in (400, 422) or _context_rejected(body):
                raise
            if "stream_options" in kwargs and "stream_options" in str(err).lower():
                del kwargs["stream_options"]
                log_event("openai_stream_options_fallback", provider=provider)
                continue
            field = _rejected_reasoning_field(body)
            messages = kwargs["messages"]
            if not field or not any(field in msg for msg in messages):
                raise
            # Only the outgoing view changes. Never edit persisted messages
            # or discard a different reasoning field accepted by the endpoint.
            kwargs["messages"] = [
                {k: v for k, v in msg.items() if k != field} for msg in messages
            ]
            log_event("openai_reasoning_fallback", provider=provider, field=field)


def _rejected_reasoning_field(body: Any) -> str | None:
    """Distinguish unsupported extensions from required or malformed reasoning."""
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        body = body.get("detail", body)
    for error in body if isinstance(body, list) else [body]:
        if isinstance(error, str):
            error = {"message": error}
        if not isinstance(error, dict):
            continue
        message = str(error.get("message") or error.get("msg") or "").lower()
        code = str(error.get("code") or error.get("type") or "").lower()
        rejected = code in ("extra_forbidden", "unknown_parameter", "unsupported_parameter")
        if not rejected and not re.search(
            r"\b(?:(?:unknown|unrecognized|unexpected|unsupported) "
            r"(?:(?:request |keyword )?(?:parameter|argument|field|property|key)s?|reasoning_\w+)"
            r"|not supported|not permitted|not allowed|does not support)\b", message,
        ):
            continue
        # Validation errors can include the entire rejected input. Inspect
        # only the field location and diagnostic, never the echoed payload.
        location = error.get("param") or error.get("loc")
        if isinstance(location, list) and location:
            location = location[-1]
        target = str(location).lower() if location else message
        match = re.search(r"\b(reasoning_content|reasoning_details)\b", target)
        if match:
            return match.group(1)
    return None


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
