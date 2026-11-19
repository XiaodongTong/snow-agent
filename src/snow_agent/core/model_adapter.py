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

Two adapters ship: OpenAI Chat Completions via :func:`litellm.acompletion`
(model ``openai/<model>``) and the Anthropic Messages protocol for
MiniMax-style Anthropic endpoints via a direct httpx streaming transport
that POSTs to ``<base_url>/v1/messages``. The direct transport is used
because litellm-core 1.110.0's ``anthropic_messages`` passthrough imports
the proxy-only ``fastapi`` dependency at module level, and its generic
completion transform cannot carry native thinking blocks; the raw Anthropic
SSE frames let this adapter assemble thinking blocks (with signature
fields), text blocks and ``tool_use`` blocks verbatim and replay them only
in this adapter's own conversation history.

litellm and httpx are imported lazily (through :func:`import_litellm` and
:func:`_anthropic_async_client`) so importing this module never loads them;
tests patch those seams with fakes. Errors are mapped to :class:`SnowError`
codes (``model_auth_failed``, ``model_rate_limited``,
``model_request_failed``, ``model_stream_interrupted``) carrying the
provider status code and error category only - never the API key, auth
headers or provider error bodies.
Logging records protocol, provider and status code only.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .agent_models import ModelEntry
from .errors import SnowError
from .logutil import log_event

#: ``max_tokens`` sent with every Anthropic Messages request; the parameter
#: is required by the API and no per-entry override exists in models.yaml.
ANTHROPIC_MAX_TOKENS = 32768

#: ``anthropic-version`` header sent with every Anthropic Messages request.
_ANTHROPIC_API_VERSION = "2023-06-01"

#: Read/write/pool timeout (seconds) for the direct httpx transport; the
#: agent loop keeps its own per-request deadline on top of this guard.
_ANTHROPIC_HTTP_TIMEOUT = 120.0

#: Connect timeout (seconds) for the direct httpx transport.
_ANTHROPIC_HTTP_CONNECT_TIMEOUT = 30.0

#: OpenAI model id that needs ``reasoning_effort="none"`` on tool calls.
_REASONING_NONE_MODEL = "gpt-6-luna"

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


def import_litellm() -> Any:
    """Lazy litellm import seam; tests replace this with a fake module."""
    import litellm

    return litellm


def _anthropic_async_client() -> Any:
    """Build the streaming HTTP client for Anthropic Messages requests.

    Module-level seam so tests inject an ``httpx.AsyncClient`` with a
    scripted transport; like litellm, httpx is imported only here, never at
    module import time.
    """
    import httpx

    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            _ANTHROPIC_HTTP_TIMEOUT, connect=_ANTHROPIC_HTTP_CONNECT_TIMEOUT
        )
    )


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


async def _aclose_quietly(iterator: Any) -> None:
    """Close an underlying stream iterator without raising."""
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - teardown must not mask the real outcome
        pass


def _status_code(err: BaseException) -> int | None:
    """The provider HTTP status carried by a litellm exception, if any."""
    status = getattr(err, "status_code", None)
    if isinstance(status, int):
        return status
    return None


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
            next_steps=(
                f"Check the key file {entry.api_key_path} named by"
                f" model entry {entry.id!r} in the models.yaml file.",
            ),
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
        self, history: list[dict[str, Any]], tools: list[dict], api_key: str
    ) -> AsyncIterator[TextDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone]:
        """Run one model response; yields neutral events, raises SnowError."""
        raise NotImplementedError


# ---- OpenAI Chat Completions ---------------------------------------------------


class OpenAIModelAdapter(ModelAdapter):
    """OpenAI Chat Completions adapter routed through litellm.

    History is the OpenAI chat message format; assistant messages keep
    ``tool_calls`` verbatim and tool results ride back as ``tool`` role
    messages with ``tool_call_id``. Streaming ``tool_calls`` deltas are
    aggregated by call index (arguments fragments concatenated, then parsed
    once the stream finishes).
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
        self, history: list[dict[str, Any]], tools: list[dict], api_key: str
    ) -> AsyncIterator[TextDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone]:
        litellm = import_litellm()
        kwargs: dict[str, Any] = {
            "model": f"openai/{self._entry.model}",
            "messages": history,
            "tools": _openai_tools(tools),
            "stream": True,
            "base_url": self._entry.base_url,
            "api_key": api_key,
        }
        if self._entry.model == _REASONING_NONE_MODEL and tools:
            kwargs["reasoning_effort"] = "none"
        log_event(
            "agent_model_request", protocol="openai", provider=self._entry.provider
        )
        try:
            response = litellm.acompletion(**kwargs)
            if inspect.isawaitable(response):
                response = await response
        except Exception as err:  # noqa: BLE001 - mapped to SnowError below
            raise _map_provider_error(self._entry, err) from err

        aggregator = _OpenAICallAggregator()
        text_parts: list[str] = []
        finished = False
        stream_iter = _iterate_stream(response)
        try:
            async for chunk in stream_iter:
                choice = _field(chunk, "choices")
                if not isinstance(choice, Sequence) or not choice:
                    continue
                first = choice[0]
                delta = _field(first, "delta") or {}
                content = _field(delta, "content")
                if isinstance(content, str) and content:
                    text_parts.append(content)
                    yield TextDelta(content)
                finish = _field(first, "finish_reason")
                if finish:
                    finished = True
                for fragment in _field(delta, "tool_calls") or ():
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
            await _aclose_quietly(stream_iter)
            await _aclose_quietly(response)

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
    httpx transport (litellm-core's ``anthropic_messages`` passthrough needs
    the proxy-only ``fastapi`` dependency, so it is not used here). The
    response is raw Anthropic SSE, so this adapter assembles content blocks
    itself:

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
        self, history: list[dict[str, Any]], tools: list[dict], api_key: str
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
            next_steps=(
                f"Check the key file {entry.api_key_path} named by"
                f" model entry {entry.id!r} in the models.yaml file.",
            ),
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
            next_steps=(
                f"Check the key file {entry.api_key_path} named by"
                f" model entry {entry.id!r} in the models.yaml file.",
            ),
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


# ---- shared stream plumbing ----------------------------------------------------


async def _iterate_stream(response: Any) -> AsyncIterator[Any]:
    """Iterate a provider stream regardless of its sync or async shape.

    litellm hands back an async iterator for both shipped paths; a sync
    iterator is pulled through ``asyncio.to_thread`` so a blocking SDK
    cannot stall the event loop.
    """
    if hasattr(response, "__aiter__"):
        async for chunk in response:
            yield chunk
        return
    iterator = iter(response)
    sentinel = object()
    while True:
        chunk = await asyncio.to_thread(next, iterator, sentinel)
        if chunk is sentinel:
            return
        yield chunk
