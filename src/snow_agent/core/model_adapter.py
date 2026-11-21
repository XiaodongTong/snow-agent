"""Model protocol adapters for the built-in agent loop.

Converts between one selected :class:`ModelEntry` (its provider protocol,
base URL and upstream model id) and a neutral agent-loop stream:

- :class:`TextDelta` - an incremental chunk of assistant text.
- :class:`ToolCall` - one complete tool call with JSON-parsed arguments.
- :class:`ToolCallInvalid` - a tool call whose argument JSON did not parse;
  the loop pairs an ``invalid_params`` error result with its call id.
- :class:`AssistantDone` - the protocol-native assistant message to append
  to the adapter-owned conversation history.
- :class:`StreamDone` - the model finished this response; when no tool
  calls were emitted the accumulated text is the final answer.

Two adapters ship. OpenAI Chat Completions runs on the official
``openai`` SDK (:class:`openai.AsyncOpenAI` with the entry's base URL and
key, retries off) so SSE framing, streamed ``tool_calls`` parsing and the
error taxonomy stay maintained upstream; the configured model id is sent
without a provider prefix and thinking intensities map to
``reasoning_effort`` or provider-specific body fields. The Anthropic
Messages protocol for MiniMax-style endpoints stays on a direct httpx
streaming transport posting to ``<base_url>/v1/messages``; raw SSE frames
let this adapter assemble thinking blocks (with signature fields), text
blocks and ``tool_use`` blocks verbatim and replay them only in this
adapter's own conversation history, while thinking intensities map to the
``thinking`` body parameter.

The SDK and httpx clients are imported lazily (through
:func:`_openai_sdk_client` and :func:`_anthropic_async_client`) so
importing this module never loads them; tests patch those seams with
fakes. Errors are mapped to :class:`SnowError` codes
(``model_auth_failed``, ``model_rate_limited``, ``model_request_failed``,
``model_stream_interrupted``) carrying the provider status code and error
category only - never the API key, auth headers or provider error bodies.
Logging records protocol, provider and status code only.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .agent_models import ModelEntry, ThinkingChoice
from .errors import SnowError
from .logutil import log_event

#: ``max_tokens`` sent with every Anthropic Messages request; the parameter
#: is required by the API and no per-entry override exists in models.yaml.
ANTHROPIC_MAX_TOKENS = 32768

#: ``anthropic-version`` header sent with every Anthropic Messages request.
_ANTHROPIC_API_VERSION = "2023-06-01"

#: Read/write/pool timeout (seconds) for the model transports; the agent
#: loop keeps its own per-request deadline on top of this guard.
_HTTP_TIMEOUT = 120.0

#: Connect timeout (seconds) for the model transports.
_HTTP_CONNECT_TIMEOUT = 30.0

#: Thinking budget cap for Anthropic Messages requests; must stay below
#: :data:`ANTHROPIC_MAX_TOKENS` so the answer keeps room.
_ANTHROPIC_THINKING_BUDGET_CAP = 16384

#: OpenAI model id that needs ``reasoning_effort="none"`` on tool calls.
_REASONING_NONE_MODEL = "gpt-6-luna"

#: Provider-specific request bodies for toggle-style thinking switches;
#: every other provider gets the common ``enable_thinking`` flag.
_TOGGLE_THINKING_BODIES: dict[str, Callable[[bool], dict[str, Any]]] = {
    "zhipu": lambda on: {"thinking": {"type": "enabled" if on else "disabled"}},
    "zai": lambda on: {"thinking": {"type": "enabled" if on else "disabled"}},
}

_UNKNOWN_PROTOCOL_MESSAGE = (
    "Set 'protocol' of the model entry to 'openai' or 'anthropic'."
)


@dataclass(frozen=True)
class TextDelta:
    """One incremental chunk of assistant answer text."""

    text: str


@dataclass(frozen=True)
class ToolCall:
    """One complete tool call; ``arguments`` is already JSON-parsed."""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolCallInvalid:
    """A tool call whose argument JSON did not parse; never executed."""

    call_id: str
    name: str
    raw_args: str


@dataclass(frozen=True)
class AssistantDone:
    """The protocol-native assistant message to append to history."""

    message: Any


@dataclass(frozen=True)
class StreamDone:
    """The model finished this response."""


def _streaming_http_client() -> Any:
    """Build one streaming HTTP client. httpx is imported only here."""
    import httpx

    return httpx.AsyncClient(
        timeout=httpx.Timeout(_HTTP_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT)
    )


def _openai_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``openai`` SDK client for Chat Completions requests.

    Module-level seam so tests inject a client bound to a scripted
    transport. The SDK retries nothing (``max_retries=0``): the agent
    loop owns the deadlines and cancellation semantics, so a silent
    retry would break both.
    """
    import httpx2
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_HTTP_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT),
    )


def _anthropic_async_client() -> Any:
    """Build the streaming HTTP client for Anthropic Messages requests.

    Module-level seam so tests inject an ``httpx.AsyncClient`` with a
    scripted transport.
    """
    return _streaming_http_client()


def build_adapter(entry: ModelEntry) -> ModelAdapter:
    """Build the protocol adapter for ``entry``; unknown protocols fail."""
    if entry.protocol == "openai":
        return OpenAIModelAdapter(entry)
    if entry.protocol == "anthropic":
        return AnthropicModelAdapter(entry)
    raise SnowError(
        "model_protocol_unsupported",
        f"Model entry {entry.id!r} uses unsupported protocol {entry.protocol!r}.",
        next_steps=(_UNKNOWN_PROTOCOL_MESSAGE,),
        details={"model_id": entry.id, "protocol": entry.protocol},
    )


# ---- shared helpers -----------------------------------------------------------


def _field(obj: Any, name: str) -> Any:
    """Read ``name`` from a dict or an attribute object; ``None`` if absent."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _clip_utf8(text: str, budget: int) -> str:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes on a character boundary."""
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out)


async def _aclose_quietly(resource: Any) -> None:
    """Close a stream, SDK client or httpx client without raising.

    httpx clients expose ``aclose``; the openai SDK's clients and streams
    expose an async ``close`` - both shapes are honoured.
    """
    close = getattr(resource, "aclose", None)
    if close is None:
        close = getattr(resource, "close", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - teardown must not mask the real outcome
        pass


def _status_code(err: BaseException) -> int | None:
    """The provider HTTP status carried by an exception, if any."""
    status = getattr(err, "status_code", None)
    if isinstance(status, int):
        return status
    return None


def _credential_step(entry: ModelEntry) -> str:
    """The recovery step naming where this entry's key lives."""
    if entry.api_key is not None:
        return (
            f"Check the inline 'api_key' of model entry {entry.id!r}"
            " in the models.yaml file."
        )
    return (
        f"Check the key file {entry.api_key_path} named by"
        f" model entry {entry.id!r} in the models.yaml file."
    )


def _map_provider_error(entry: ModelEntry, err: BaseException) -> SnowError:
    """Map a provider/stream exception to a SnowError with a safe message.

    The message carries the failure category and provider status code only;
    API key material, auth headers and provider error bodies never enter it.
    """
    protocol = entry.protocol
    provider = entry.provider
    status = _status_code(err)
    log_event(
        "agent_model_error",
        protocol=protocol,
        provider=provider,
        status_code=status,
        category=type(err).__name__,
    )
    if status in (401, 403):
        return SnowError(
            "model_auth_failed",
            f"The {provider} endpoint rejected the credentials"
            f" (HTTP {status}) for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    if status == 429:
        return SnowError(
            "model_rate_limited",
            f"The {provider} endpoint returned HTTP 429 (rate limited)"
            f" for model {entry.id!r}.",
            next_steps=("Retry after a short wait, or switch to another model.",),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    return SnowError(
        "model_request_failed",
        f"The request to the {provider} endpoint for model {entry.id!r} failed"
        + (f" (HTTP {status})." if status is not None else "."),
        next_steps=(
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists.",
        ),
        details={"model_id": entry.id, "provider": provider, "status_code": status},
    )


def _stream_interrupted(entry: ModelEntry) -> SnowError:
    return SnowError(
        "model_stream_interrupted",
        f"The response stream of model {entry.id!r} ended before the"
        " provider reported completion.",
        next_steps=("Retry the task; repeated interruptions suggest a"
                    " connectivity or endpoint problem.",),
        details={"model_id": entry.id, "provider": entry.provider},
    )


class ModelAdapter:
    """Base class: one instance per conversation entry.

    Subclasses own the protocol-native message format of ``history``; the
    loop only appends what :meth:`user_message`, :meth:`tool_results_message`
    and :class:`AssistantDone` produce.
    """

    def __init__(self, entry: ModelEntry) -> None:
        self._entry = entry

    @property
    def entry(self) -> ModelEntry:
        """The model entry this adapter was built for."""
        return self._entry

    @property
    def protocol(self) -> str:
        """The provider protocol name, e.g. ``openai`` or ``anthropic``."""
        return self._entry.protocol

    def user_message(self, text: str) -> dict[str, Any]:
        """The protocol-native user message for ``text``."""
        raise NotImplementedError

    def tool_results_message(
        self,
        calls: Sequence[ToolCall | ToolCallInvalid],
        results: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """The protocol-native messages pairing every call id with its result.

        Returns the messages to extend history with (the OpenAI chat
        protocol needs one ``tool`` message per call; Anthropic needs one
        ``user`` message holding the ``tool_result`` blocks in call order).
        """
        raise NotImplementedError

    def stream(
        self,
        history: list[dict[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[TextDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone]:
        """Run one model response; yields neutral events, raises SnowError.

        ``thinking`` selects the request's thinking intensity built from
        the entry's reasoning options; ``None`` keeps the provider's
        default behaviour.
        """
        raise NotImplementedError


# ---- OpenAI Chat Completions ---------------------------------------------------


class OpenAIModelAdapter(ModelAdapter):
    """OpenAI Chat Completions adapter over the official ``openai`` SDK.

    The SDK client posts to ``<base_url>/chat/completions`` with the
    configured model id. History is the OpenAI chat message format;
    assistant messages keep ``tool_calls`` verbatim and tool results ride
    back as ``tool`` role messages with ``tool_call_id``. Streaming
    ``tool_calls`` deltas are aggregated by call index (arguments fragments
    concatenated, then parsed once the stream finishes). Thinking
    intensities map to ``reasoning_effort`` for effort levels and to
    provider-specific body fields for toggle/budget switches.
    """

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(
        self,
        calls: Sequence[ToolCall | ToolCallInvalid],
        results: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(result),
            }
            for call, result in zip(calls, results, strict=True)
        ]

    async def stream(
        self,
        history: list[dict[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[TextDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone]:
        tool_schemas = _openai_tools(tools)
        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "messages": history,
            "stream": True,
        }
        if tool_schemas:
            request_kwargs["tools"] = tool_schemas
        effort, extra_body = _openai_thinking_params(self._entry, tool_schemas, thinking)
        if effort is not None:
            request_kwargs["reasoning_effort"] = effort
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        log_event(
            "agent_model_request", protocol="openai", provider=self._entry.provider
        )
        aggregator = _OpenAICallAggregator()
        text_parts: list[str] = []
        client = _openai_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        try:
            sdk_stream = await client.chat.completions.create(**request_kwargs)
            finished = False
            async for chunk in sdk_stream:
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                delta = getattr(choice, "delta", None)
                content = getattr(delta, "content", None) if delta is not None else None
                if isinstance(content, str) and content:
                    text_parts.append(content)
                    yield TextDelta(content)
                if getattr(choice, "finish_reason", None):
                    finished = True
                fragments = getattr(delta, "tool_calls", None) if delta is not None else None
                for fragment in fragments or ():
                    aggregator.add(fragment)
            if not finished:
                raise _stream_interrupted(self._entry)
        except SnowError:
            raise
        except (GeneratorExit, asyncio.CancelledError):
            raise
        except Exception as err:  # noqa: BLE001 - mapped to SnowError below
            raise _map_provider_error(self._entry, err) from err
        finally:
            if sdk_stream is not None:
                await _aclose_quietly(sdk_stream)
            await _aclose_quietly(client)

        message: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(text_parts) or None,
        }
        calls = aggregator.finish()
        if calls:
            message["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.raw_args},
                }
                for call in calls
            ]
        yield AssistantDone(message)
        for call in calls:
            yield _parsed_call_event(call)
        yield StreamDone()


def _openai_thinking_params(
    entry: ModelEntry, tool_schemas: list[dict[str, Any]], thinking: ThinkingChoice | None
) -> tuple[str | None, dict[str, Any]]:
    """The reasoning effort and extra body fields for one request.

    An explicit selection wins: effort levels become ``reasoning_effort``,
    toggle switches map through :data:`_TOGGLE_THINKING_BODIES` (default
    ``enable_thinking``) and token budgets ride as ``thinking_budget``.
    Without a selection the legacy behaviour stands - models that must not
    reason while calling tools request ``reasoning_effort="none"``.
    """
    if thinking is not None:
        if thinking.kind == "effort" and thinking.effort:
            return thinking.effort, {}
        if thinking.kind == "toggle" and thinking.enabled is not None:
            builder = _TOGGLE_THINKING_BODIES.get(entry.provider)
            if builder is not None:
                return None, builder(thinking.enabled)
            return None, {"enable_thinking": thinking.enabled}
        if thinking.kind == "budget" and thinking.budget_tokens:
            return None, {"thinking_budget": thinking.budget_tokens}
        return None, {}
    if entry.model == _REASONING_NONE_MODEL and tool_schemas:
        return "none", {}
    return None, {}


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


def _openai_tools(tools: list[dict]) -> list[dict[str, Any]]:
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
    call: _AggregatedCall,
) -> ToolCall | ToolCallInvalid:
    """Parse aggregated arguments; unparseable JSON yields the invalid event."""
    try:
        arguments = json.loads(call.raw_args) if call.raw_args.strip() else {}
    except ValueError:
        return ToolCallInvalid(
            call_id=call.call_id, name=call.name, raw_args=call.raw_args
        )
    if not isinstance(arguments, dict):
        return ToolCallInvalid(
            call_id=call.call_id, name=call.name, raw_args=call.raw_args
        )
    return ToolCall(call_id=call.call_id, name=call.name, arguments=arguments)


# ---- Anthropic Messages (native passthrough) -----------------------------------


class AnthropicModelAdapter(ModelAdapter):
    """Anthropic Messages adapter for MiniMax-style ``/v1/messages`` endpoints.

    Requests POST directly to ``<base_url>/v1/messages`` over a streaming
    httpx transport. The response is raw Anthropic SSE, so this adapter
    assembles content blocks itself:

    - ``thinking`` blocks keep every field verbatim, including ``signature``
      assembled from ``signature_delta`` fragments;
    - ``text`` blocks surface as :class:`TextDelta` events;
    - ``tool_use`` blocks accumulate ``input_json_delta`` fragments into
      their ``input`` object and surface as :class:`ToolCall` events.

    History is the Anthropic messages format: assistant turns are content
    block lists replayed as-is (thinking included) in this adapter's own
    request context, and tool results go back as one ``user`` message of
    ``tool_result`` blocks preserving call order. No system prompt is sent.
    """

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "text", "text": text}]}

    def tool_results_message(
        self,
        calls: Sequence[ToolCall | ToolCallInvalid],
        results: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call.call_id,
                        "content": json.dumps(result),
                    }
                    for call, result in zip(calls, results, strict=True)
                ],
            }
        ]

    async def stream(
        self,
        history: list[dict[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[TextDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone]:
        import httpx  # lazy: importing this module must not load httpx

        url = self._entry.base_url.rstrip("/") + "/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_API_VERSION,
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        body: dict[str, Any] = {
            "model": self._entry.model,
            "messages": history,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "stream": True,
        }
        thinking_body = _anthropic_thinking_body(thinking)
        if thinking_body is not None:
            body["thinking"] = thinking_body
        tool_schemas = _anthropic_tools(tools)
        if tool_schemas:
            body["tools"] = tool_schemas
        log_event(
            "agent_model_request", protocol="anthropic", provider=self._entry.provider
        )
        client = _anthropic_async_client()
        try:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                if not 200 <= response.status_code < 300:
                    body_bytes = await response.aread()
                    raise _map_anthropic_status_error(
                        self._entry,
                        response.status_code,
                        _error_type_of(body_bytes),
                    )
                assembler = _AnthropicBlockAssembler(self._entry)
                finished = False
                try:
                    async for frame in _sse_frames(response.aiter_bytes()):
                        for payload in _sse_payloads(frame):
                            if not isinstance(payload, dict):
                                continue
                            event_type = payload.get("type")
                            if event_type == "content_block_start":
                                assembler.start_block(payload)
                            elif event_type == "content_block_delta":
                                event = assembler.add_delta(payload)
                                if isinstance(event, TextDelta):
                                    yield event
                            elif event_type == "content_block_stop":
                                for event in assembler.stop_block(payload):
                                    yield event
                            elif event_type == "message_stop":
                                finished = True
                            elif event_type == "error":
                                raise _anthropic_error_event(self._entry, payload)
                    if not finished:
                        raise _stream_interrupted(self._entry)
                except SnowError:
                    raise
                except (GeneratorExit, asyncio.CancelledError):
                    raise
                except Exception as err:  # noqa: BLE001 - mapped to SnowError below
                    raise _map_provider_error(self._entry, err) from err
        except httpx.HTTPError as err:  # noqa: BLE001 - mapped to SnowError below
            raise _map_provider_error(self._entry, err) from err
        finally:
            await _aclose_quietly(client)

        yield AssistantDone(assembler.assistant_message())
        yield StreamDone()


def _anthropic_tools(tools: list[dict]) -> list[dict[str, Any]] | None:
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


def _anthropic_thinking_body(thinking: ThinkingChoice | None) -> dict[str, Any] | None:
    """The Anthropic ``thinking`` body parameter for one selection.

    Budget selections map to ``{type: enabled, budget_tokens: N}`` capped
    below :data:`ANTHROPIC_MAX_TOKENS`; a thinking ``on`` toggle enables
    the default budget. Effort levels and ``off`` toggles send nothing -
    the endpoint keeps its default behaviour.
    """
    if thinking is None:
        return None
    if thinking.kind == "budget" and thinking.budget_tokens:
        budget = min(int(thinking.budget_tokens), _ANTHROPIC_THINKING_BUDGET_CAP)
        return {"type": "enabled", "budget_tokens": budget}
    if thinking.kind == "toggle" and thinking.enabled:
        return {"type": "enabled", "budget_tokens": _ANTHROPIC_THINKING_BUDGET_CAP}
    return None


def _sse_payloads(chunk: Any) -> Iterable[dict[str, Any]]:
    """Yield the JSON payload of every ``data:`` line in one SSE frame.

    The httpx transport yields complete SSE frame bytes; some wrappers hand
    through decoded event dicts instead. Unparseable data lines are skipped
    so keepalive noise never aborts a healthy stream.
    """
    if isinstance(chunk, dict):
        yield chunk
        return
    if isinstance(chunk, (bytes, bytearray)):
        lines = bytes(chunk).decode("utf-8", errors="replace").splitlines()
    elif isinstance(chunk, str):
        lines = chunk.splitlines()
    else:
        return
    for line in lines:
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[len("data:") :].strip())
        except ValueError:
            continue
        if isinstance(payload, dict):
            yield payload


async def _sse_frames(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Yield complete SSE frames from the raw ``aiter_bytes`` chunks.

    HTTP chunk boundaries follow packets, not SSE frames, so a frame can
    straddle two chunks; bytes are buffered until the blank-line frame
    terminator arrived. CR-LF terminators are normalized to LF in the buffer
    domain: a trailing ``\\r`` is carried across the chunk boundary so a
    ``\\r\\n`` pair split over two chunks is still normalized. A trailing
    incomplete frame is flushed at end of stream so its complete data lines
    still parse before the interrupted-stream check runs.
    """
    buffer = b""
    trailing_cr = False
    async for chunk in chunks:
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        chunk = bytes(chunk)
        if trailing_cr:
            chunk = b"\r" + chunk
            trailing_cr = False
        if chunk.endswith(b"\r"):
            trailing_cr = True
            chunk = chunk[:-1]
        buffer += chunk.replace(b"\r\n", b"\n")
        while True:
            boundary = buffer.find(b"\n\n")
            if boundary < 0:
                break
            yield buffer[: boundary + 2]
            buffer = buffer[boundary + 2 :]
    if trailing_cr:
        buffer += b"\r"
    if buffer.strip():
        yield buffer


def _error_type_of(body_bytes: bytes) -> str | None:
    """The provider error ``type`` inside a non-2xx body, for logging only.

    The body itself never reaches messages, next steps, details or logs.
    """
    try:
        payload = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict) and isinstance(error.get("type"), str):
        return error["type"]
    return None


def _map_anthropic_status_error(
    entry: ModelEntry, status: int, error_type: str | None
) -> SnowError:
    """Map a non-2xx HTTP status to a SnowError before streaming starts.

    Only the status code and error category are reported; the response body,
    headers and API key never enter the message, next steps, details or logs.
    """
    log_event(
        "agent_model_error",
        protocol="anthropic",
        provider=entry.provider,
        status_code=status,
        category=error_type or "http_error",
    )
    if status in (401, 403):
        return SnowError(
            "model_auth_failed",
            f"The {entry.provider} endpoint rejected the credentials"
            f" (HTTP {status}) for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": entry.provider, "status_code": status},
        )
    if status == 429:
        return SnowError(
            "model_rate_limited",
            f"The {entry.provider} endpoint returned HTTP 429 (rate limited)"
            f" for model {entry.id!r}.",
            next_steps=("Retry after a short wait, or switch to another model.",),
            details={"model_id": entry.id, "provider": entry.provider, "status_code": status},
        )
    next_steps = (
        (
            "Verify the model id and base_url of the model entry in the"
            " models.yaml file, then retry."
        )
        if status == 404
        else (
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists."
        )
    )
    return SnowError(
        "model_request_failed",
        f"The request to the {entry.provider} endpoint for model {entry.id!r}"
        f" failed (HTTP {status}).",
        next_steps=(next_steps,),
        details={"model_id": entry.id, "provider": entry.provider, "status_code": status},
    )


class _AnthropicBlockAssembler:
    """Assembles Anthropic content blocks from streamed SSE events."""

    def __init__(self, entry: ModelEntry) -> None:
        self._entry = entry
        self._blocks: dict[int, dict[str, Any]] = {}
        self._fragments: dict[int, str] = {}

    def assistant_message(self) -> dict[str, Any]:
        """The native assistant message with blocks in stream order.

        Blocks that never received a ``content_block_start`` (orphan deltas
        from a malformed stream) carry no ``type`` and are dropped so the
        history stays protocol-valid.
        """
        blocks = [
            self._blocks[index]
            for index in sorted(self._blocks)
            if self._blocks[index].get("type")
        ]
        return {"role": "assistant", "content": blocks}

    def start_block(self, payload: Mapping[str, Any]) -> None:
        index = payload.get("index")
        block = payload.get("content_block")
        if not isinstance(index, int) or not isinstance(block, dict):
            return
        self._blocks[index] = dict(block)
        if block.get("type") == "tool_use":
            self._fragments[index] = ""

    def add_delta(self, payload: Mapping[str, Any]) -> TextDelta | None:
        """Apply one content block delta; text deltas surface as events."""
        index = payload.get("index")
        delta = payload.get("delta")
        if not isinstance(index, int) or not isinstance(delta, dict):
            return None
        block = self._blocks.setdefault(index, {})
        delta_type = delta.get("type")
        if delta_type == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                block["text"] = block.get("text", "") + text
                return TextDelta(text)
        elif delta_type == "thinking_delta":
            text = delta.get("thinking")
            if isinstance(text, str) and text:
                block["thinking"] = block.get("thinking", "") + text
        elif delta_type == "signature_delta":
            text = delta.get("signature")
            if isinstance(text, str) and text:
                block["signature"] = block.get("signature", "") + text
        elif delta_type == "input_json_delta":
            partial = delta.get("partial_json")
            if isinstance(partial, str):
                self._fragments[index] = self._fragments.get(index, "") + partial
        return None

    def stop_block(self, payload: Mapping[str, Any]) -> list[ToolCall | ToolCallInvalid]:
        """Finalize a block; completed tool_use blocks emit call events."""
        index = payload.get("index")
        block = self._blocks.get(index) if isinstance(index, int) else None
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            return []
        raw = self._fragments.get(index, "")
        try:
            arguments = json.loads(raw) if raw.strip() else {}
        except ValueError:
            arguments = None
        if not isinstance(arguments, dict):
            self._fragments[index] = raw
            block["input"] = {}  # history keeps a protocol-valid tool_use block
            return [
                ToolCallInvalid(
                    call_id=str(block.get("id", "")),
                    name=str(block.get("name", "")),
                    raw_args=raw,
                )
            ]
        block["input"] = arguments
        self._fragments.pop(index, None)
        return [
            ToolCall(
                call_id=str(block.get("id", "")),
                name=str(block.get("name", "")),
                arguments=arguments,
            )
        ]


def _anthropic_error_event(entry: ModelEntry, payload: Mapping[str, Any]) -> SnowError:
    """Map a streamed Anthropic ``error`` event to a SnowError code.

    Only the error category and provider status code are reported; the
    provider's error body never reaches the message, next steps or details.
    """
    error = payload.get("error")
    error_type = error.get("type") if isinstance(error, dict) else None
    status = payload.get("status_code")
    status = status if isinstance(status, int) else None
    log_event(
        "agent_model_error",
        protocol="anthropic",
        provider=entry.provider,
        status_code=status,
        category=error_type if isinstance(error_type, str) else "unknown",
    )
    if error_type == "authentication_error" or status in (401, 403):
        return SnowError(
            "model_auth_failed",
            f"The {entry.provider} endpoint rejected the credentials"
            f" (error type {error_type or 'authentication_error'})"
            f" for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": entry.provider},
        )
    if error_type == "rate_limit_error" or status == 429:
        return SnowError(
            "model_rate_limited",
            f"The {entry.provider} endpoint rate limited model {entry.id!r}.",
            next_steps=("Retry after a short wait, or switch to another model.",),
            details={"model_id": entry.id, "provider": entry.provider},
        )
    return SnowError(
        "model_request_failed",
        f"The {entry.provider} endpoint reported an error"
        f" (error type {error_type or 'unknown'}) for model {entry.id!r}.",
        next_steps=(
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists.",
        ),
        details={"model_id": entry.id, "provider": entry.provider},
    )


