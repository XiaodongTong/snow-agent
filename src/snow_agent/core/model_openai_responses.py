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

from .agent_images import ImagePart
from .agent_models import ModelEntry, ThinkingChoice
from .agent_usage import TokenUsage, extract_openai_responses_usage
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
    history_has_tool_images,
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
    only completed native reasoning items with encrypted state are replayable.
    """

    wire_api = "responses"

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        neutral: list[NeutralMessage] = []
        for item in history:
            neutral.extend(normalize_neutral_message(item))

        out: list[dict[str, Any]] = []
        for msg in neutral:
            if msg.role == "user" and any(isinstance(p, ImagePart) for p in msg.parts):
                content = [
                    {"type": "input_image", "image_url": p.data_url}
                    if isinstance(p, ImagePart)
                    else {"type": "input_text", "text": p.text}
                    for p in msg.parts if isinstance(p, (ImagePart, TextPart))
                ]
                out.append({"role": "user", "content": content})
                continue
            if msg.role in ("system", "user"):
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                out.append({"role": msg.role, "content": text})
            elif msg.role == "assistant":
                same_source = msg.reasoning_source == self._reasoning_source
                for p in msg.parts:
                    if isinstance(p, TextPart) and p.text:
                        message = {"role": "assistant", "content": p.text}
                        if same_source and p.phase in ("commentary", "final_answer"):
                            message["phase"] = p.phase
                        out.append(message)
                    elif isinstance(p, ToolCallPart):
                        out.append({
                            "type": "function_call",
                            "call_id": p.call_id,
                            "name": p.name,
                            "arguments": p.raw_args,
                        })
                    elif (
                        same_source and isinstance(p, OpaqueReasoningPart)
                        and p.protocol == self.wire_api
                    ):
                        item = _reasoning_item(p.data)
                        if item is not None:
                            out.append(item)
            elif msg.role == "tool":
                for p in msg.parts:
                    if not isinstance(p, ToolResultPart):
                        continue
                    text = self.tool_result_content(p)
                    if p.images:
                        output: Any = [
                            {"type": "input_text", "text": text},
                            *(
                                {"type": "input_image", "image_url": img.data_url}
                                for img in p.images
                            ),
                        ]
                    else:
                        output = text
                    out.append(
                        {
                            "type": "function_call_output",
                            "call_id": p.call_id,
                            "output": output,
                        }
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
        TextDelta | ThinkingDelta | ThinkingEnded | ToolCall | ToolCallInvalid
        | AssistantDone | StreamDone
    ]:
        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "input": self.encode_history(history),
            "stream": True,
            "store": False,
            "include": ["reasoning.encrypted_content"],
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
        wire_api = self.wire_api
        log_event(
            "agent_model_request",
            protocol="openai",
            provider=self._entry.provider,
            wire_api=wire_api,
        )
        output = _ResponseOutput()
        reasoning_parts: list[str] = []
        captured_usage: TokenUsage | None = None
        client = _openai_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        try:
            sdk_stream = await client.responses.create(**request_kwargs)
            status = None
            in_summary = False
            async for event in sdk_stream:
                kind = _field(event, "type")
                if in_summary and kind in (
                    "response.reasoning_summary_text.done",
                    "response.output_item.done",
                    "response.function_call_arguments.delta",
                    "response.completed",
                    "response.incomplete",
                ):
                    in_summary = False
                    yield ThinkingEnded()
                if kind == "response.output_text.delta":
                    content = _field(event, "delta")
                    if isinstance(content, str) and content:
                        output.add_text(_field(event, "output_index"), content)
                        in_summary = False
                        yield TextDelta(content)
                elif kind == "response.reasoning_summary_text.delta":
                    summary = _field(event, "delta")
                    if isinstance(summary, str) and summary:
                        reasoning_parts.append(summary)
                        # Display-only: the ThinkingPart below is assembled
                        # from reasoning_parts, so the reply text stays
                        # separate.
                        in_summary = True
                        yield ThinkingDelta(summary)
                elif kind == "response.output_item.added":
                    output.start_item(_field(event, "output_index"), _field(event, "item"))
                elif kind == "response.output_item.done":
                    output.finish_item(_field(event, "output_index"), _field(event, "item"))
                elif kind == "response.failed":
                    error = _field(_field(event, "response"), "error")
                    if hasattr(error, "model_dump"):
                        error = error.model_dump()
                    raise _stream_ended(self._entry, wire_api, sdk_stream, failed=True, body=error)
                elif kind in ("response.completed", "response.incomplete"):
                    response = _field(event, "response")
                    status = _field(response, "status") or kind.removeprefix("response.")
                    reason = _field(_field(response, "incomplete_details"), "reason")
                    captured_usage = extract_openai_responses_usage(_field(response, "usage"))
                    output.complete(_field(response, "output") or ())
            if status is None:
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

        done = StreamDone(usage=captured_usage, status=status, stop_reason=reason or status)
        neutral_parts, parsed_events = output.parts(reasoning_parts, limited=done.output_limited)
        yield AssistantDone(self._assistant_message(neutral_parts))
        for event in parsed_events:
            yield event
        yield done


class _ResponseOutput:
    """Assemble one ordered sequence, even if streamed items finish out of order."""

    def __init__(self) -> None:
        self.items: dict[int, Any] = {}
        self.started_calls: dict[int, Any] = {}
        self.text: dict[int, list[str]] = {}
        self._next = 0

    def add_text(self, index: int | None, delta: str) -> None:
        self.text.setdefault(self._next if index is None else index, []).append(delta)

    def start_item(self, index: int | None, item: Any) -> None:
        if _field(item, "type") == "function_call":
            self.started_calls[self._next if index is None else index] = item

    def finish_item(self, index: int | None, item: Any) -> None:
        if index is None:
            # Unindexed streams may omit message.done after the text deltas.
            index = self._next
            if index in self.text and _field(item, "type") != "message":
                index += 1
        self.items[index] = item
        self._next = max(self._next, index + 1)

    def complete(self, output: Sequence[Any]) -> None:
        # The final snapshot and item.done describe the same output. Some
        # endpoints only supply encrypted state in one of them.
        for index, item in enumerate(output):
            if (
                index not in self.items or _reasoning_item(item) is not None
                or (_field(item, "type") == "function_call"
                    and _field(item, "status") in ("incomplete", "in_progress"))
            ):
                self.items[index] = item

    def parts(
        self, reasoning_parts: list[str], *, limited: bool = False,
    ) -> tuple[list[NeutralPart], list[ToolCall | ToolCallInvalid]]:
        neutral_parts: list[NeutralPart] = []
        if reasoning_parts:
            neutral_parts.append(ThinkingPart(thinking="".join(reasoning_parts), signature=None))
        parsed_events: list[ToolCall | ToolCallInvalid] = []
        indices = self.items.keys() | self.text.keys()
        if limited:
            indices.update(self.started_calls)
        for index in sorted(indices):
            item = self.items.get(index, self.started_calls.get(index))
            kind = _field(item, "type")
            if kind == "reasoning":
                payload = _reasoning_item(item)
                if payload is not None:
                    neutral_parts.append(
                        OpaqueReasoningPart(payload, protocol=OpenAIResponsesModelAdapter.wire_api)
                    )
                continue
            if kind == "message" or index in self.text:
                text = "".join(self.text.get(index, ())) or "".join(
                    _field(part, "text") or "" for part in _field(item, "content") or ()
                    if _field(part, "type") == "output_text"
                )
                if text:
                    phase = _field(item, "phase")
                    neutral_parts.append(TextPart(
                        text, phase=phase if phase in ("commentary", "final_answer") else None
                    ))
            if kind != "function_call":
                continue
            call_index = len(parsed_events)
            call = _AggregatedCall(
                index=call_index,
                call_id=str(_field(item, "call_id") or f"call_{call_index}"),
                name=str(_field(item, "name") or ""),
                raw_args=str(_field(item, "arguments") or ""),
            )
            # Only a finished item can authorize execution. A parseable prefix
            # of an incomplete item is not evidence the call was finished.
            incomplete = (
                index not in self.items
                or _field(item, "status") in ("incomplete", "in_progress")
                or (limited and not call.raw_args.strip())
            )
            event = _parsed_call_event(call, incomplete=incomplete)
            parsed_events.append(event)
            neutral_parts.append(
                ToolCallPart(
                    call_id=call.call_id,
                    name=call.name,
                    arguments=event.arguments if isinstance(event, ToolCall) else None,
                    raw_args=call.raw_args,
                )
            )
        return neutral_parts, parsed_events


def _reasoning_item(item: Any) -> dict[str, Any] | None:
    """Only self-contained Responses reasoning items can cross a stateless request."""
    if _field(item, "type") != "reasoning":
        return None
    if hasattr(item, "model_dump"):
        item = item.model_dump(exclude_none=True)
    if not isinstance(item, Mapping):
        return None
    for key in ("id", "encrypted_content"):
        if not isinstance(item.get(key), str) or not item[key]:
            return None
    if item.get("status") not in (None, "completed"):
        return None
    payload = {
        "type": "reasoning", "id": item["id"], "encrypted_content": item["encrypted_content"]
    }
    payload["summary"] = item.get("summary") or []
    for key in ("status", "content"):
        if item.get(key) is not None:
            payload[key] = item[key]
    return payload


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
