"""OpenAI Responses API history encoding and stream parsing.

OpenAI's first-party endpoint rejects function tools combined with
reasoning on Chat Completions (HTTP 400, "use /v1/responses"), so
``openai``-protocol entries whose base URL is a bundled endpoint marked
``wire_api: responses`` in ``provider_endpoints.yaml`` are served here
instead: ``POST <base_url>/responses`` through the official ``openai``
SDK, stateless (``store: false``). Neutral history becomes Responses
input items: user and assistant text become messages, assistant tool
calls become ``function_call`` items and tool results become
``function_call_output`` items. Thinking efforts translate through the
same table as Chat Completions and are sent as ``reasoning.effort``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from .agent_models import ModelEntry, ThinkingChoice
from .agent_usage import TokenUsage, extract_openai_responses_usage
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
    ThinkingPart,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
    ToolResultPart,
    normalize_neutral_message,
)
from .model_openai import _AggregatedCall, _parsed_call_event
from .model_thinking import translate_thinking_params
from .model_transport import (
    _aclose_quietly,
    _field,
    _map_provider_error,
    _openai_sdk_client,
    _resolve_headers,
    _stream_ended,
)
from .provider_catalog import responses_base_urls


def uses_responses_api(entry: ModelEntry) -> bool:
    """Whether ``entry`` points at a bundled endpoint served via the Responses API."""
    if entry.protocol != "openai":
        return False
    base_url = entry.base_url.rstrip("/")
    return any(base_url == url.rstrip("/") for url in responses_base_urls())


class OpenAIResponsesModelAdapter(ModelAdapter):
    """OpenAI Responses adapter over the official ``openai`` SDK.

    Reasoning summaries stream as display-only :class:`ThinkingDelta`
    events and stay in neutral history as an opaque :class:`ThinkingPart`;
    they are never replayed to the endpoint. Tool calls are read from the
    completed ``function_call`` output items.
    """

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        neutral: list[NeutralMessage] = []
        for item in history:
            neutral.extend(normalize_neutral_message(item))

        out: list[dict[str, Any]] = []
        for msg in neutral:
            if msg.role in ("system", "user"):
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                out.append({"role": msg.role, "content": text})
            elif msg.role == "assistant":
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                if text:
                    out.append({"role": "assistant", "content": text})
                out.extend(
                    {
                        "type": "function_call",
                        "call_id": p.call_id,
                        "name": p.name,
                        "arguments": p.raw_args,
                    }
                    for p in msg.parts
                    if isinstance(p, ToolCallPart)
                )
            elif msg.role == "tool":
                out.extend(
                    {
                        "type": "function_call_output",
                        "call_id": p.call_id,
                        "output": self.tool_result_content(p),
                    }
                    for p in msg.parts
                    if isinstance(p, ToolResultPart)
                )
        return out

    async def _stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: Sequence[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "input": self.encode_history(history),
            "stream": True,
            "store": False,
        }
        if tools:
            request_kwargs["tools"] = _responses_tools(tools)
        # Without a chosen intensity the endpoint applies the model default;
        # the Chat Completions ``reasoning_effort="none"`` compat rule does
        # not apply here.
        if thinking is not None:
            translated = dict(translate_thinking_params(self._entry, tools, thinking))
            effort = translated.pop("reasoning_effort", None)
            if effort is not None:
                request_kwargs["reasoning"] = {"effort": effort}
            if translated:
                request_kwargs["extra_body"] = translated
        extra_headers = _resolve_headers(self._entry, api_key, self._session_id)
        if extra_headers:
            request_kwargs["extra_headers"] = extra_headers
        wire_api = "responses"
        log_event(
            "agent_model_request",
            protocol="openai",
            provider=self._entry.provider,
            wire_api=wire_api,
        )
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: list[Any] = []
        captured_usage: TokenUsage | None = None
        client = _openai_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        try:
            sdk_stream = await client.responses.create(**request_kwargs)
            finished = False
            async for event in sdk_stream:
                kind = _field(event, "type")
                if kind == "response.output_text.delta":
                    content = _field(event, "delta")
                    if isinstance(content, str) and content:
                        text_parts.append(content)
                        yield TextDelta(content)
                elif kind == "response.reasoning_summary_text.delta":
                    summary = _field(event, "delta")
                    if isinstance(summary, str) and summary:
                        reasoning_parts.append(summary)
                        # Display-only: the ThinkingPart below is assembled
                        # from reasoning_parts, so the reply text stays
                        # separate.
                        yield ThinkingDelta(summary)
                elif kind == "response.output_item.done":
                    item = _field(event, "item")
                    if _field(item, "type") == "function_call":
                        calls.append(item)
                elif kind == "response.failed":
                    error = _field(_field(event, "response"), "error")
                    if hasattr(error, "model_dump"):
                        error = error.model_dump()
                    raise _stream_ended(self._entry, wire_api, sdk_stream, failed=True, body=error)
                elif kind == "response.completed":
                    finished = True
                    # The completed response carries this request's usage.
                    captured_usage = extract_openai_responses_usage(
                        _field(_field(event, "response"), "usage")
                    )
            if not finished:
                raise _stream_ended(self._entry, wire_api, sdk_stream)
        except SnowError:
            raise
        except (GeneratorExit, asyncio.CancelledError):
            raise
        except Exception as err:  # noqa: BLE001 - mapped to SnowError below
            phase = "create_stream" if sdk_stream is None else "read_stream"
            raise _map_provider_error(
                self._entry, err, wire_api=wire_api, phase=phase, stream=sdk_stream
            ) from err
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
        parsed_events: list[ToolCall | ToolCallInvalid] = []
        for index, item in enumerate(calls):
            call = _AggregatedCall(
                index=index,
                call_id=str(_field(item, "call_id") or f"call_{index}"),
                name=str(_field(item, "name") or ""),
                raw_args=str(_field(item, "arguments") or ""),
            )
            event = _parsed_call_event(call)
            parsed_events.append(event)
            neutral_parts.append(
                ToolCallPart(
                    call_id=call.call_id,
                    name=call.name,
                    arguments=event.arguments if isinstance(event, ToolCall) else None,
                    raw_args=call.raw_args,
                )
            )
        yield AssistantDone(NeutralMessage(role="assistant", parts=tuple(neutral_parts)))
        for event in parsed_events:
            yield event
        yield StreamDone(usage=captured_usage)


def _responses_tools(tools: Sequence[dict]) -> list[dict[str, Any]]:
    """Convert flat tool schemas to Responses ``function`` tools (no wrapper)."""
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["parameters"],
        }
        for tool in tools
    ]
