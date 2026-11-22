"""Model protocol adapters for the built-in agent loop.

Converts between one selected :class:`ModelEntry` (its provider protocol,
base URL and upstream model id) and a neutral agent-loop event stream:

- :class:`TextDelta` - an incremental chunk of assistant text.
- :class:`ThinkingDelta` - an incremental chunk of model reasoning, mirrored
  for display only (the reply and neutral history never include it).
- :class:`ToolCall` - one complete tool call with JSON-parsed arguments.
- :class:`ToolCallInvalid` - a tool call whose argument JSON did not parse;
  the loop pairs an ``invalid_params`` error result with its call id.
- :class:`AssistantDone` - the neutral assistant message (:class:`NeutralMessage`)
  to append to the session's protocol-neutral conversation history.
- :class:`StreamDone` - the model finished this response; when no tool
  calls were emitted the accumulated text is the final answer.

Conversation history is stored in a protocol-neutral parts representation
(:class:`NeutralMessage` holding :class:`TextPart`, :class:`ThinkingPart`,
:class:`RedactedThinkingPart`, :class:`OpaqueReasoningPart`,
:class:`ToolCallPart` and :class:`ToolResultPart`). Each adapter translates
bidirectionally between neutral messages and its protocol-native wire format
(:meth:`ModelAdapter.encode_history` and :meth:`ModelAdapter.decode_message`),
so switching models within or across protocols preserves the conversation.

Two adapters ship, both over the shared ``httpx2`` transport stack:

- :class:`OpenAIModelAdapter` runs on the official ``openai`` SDK
  (:class:`openai.AsyncOpenAI`, retries off). Thinking intensities translate
  through the declarative mapping table in ``thinking_mappings.yaml`` (plus
  any per-provider or per-model ``thinking_params`` override in
  ``models.yaml``), with zero provider-specific branches in code.
- :class:`AnthropicModelAdapter` runs on the official ``anthropic`` SDK
  (:class:`anthropic.AsyncAnthropic`, retries off), delegating transport,
  SSE decoding and content block assembly (including ``thinking`` with
  ``signature`` and ``redacted_thinking`` blocks) to the SDK. Per-entry
  ``headers`` overrides in ``models.yaml`` allow third-party endpoints to
  customise authentication or protocol version headers.

The SDK clients are imported lazily (through :func:`_openai_sdk_client` and
:func:`_anthropic_sdk_client`) so importing this module never loads them;
tests patch those seams with fakes. Errors are mapped to :class:`SnowError`
codes (``model_auth_failed``, ``model_rate_limited``, ``model_request_failed``,
``model_stream_interrupted``) carrying the provider status code and error
category only - never the API key, auth headers or provider error bodies.
Logging records protocol, provider and status code only.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .agent_models import ModelEntry, ThinkingChoice
from .errors import SnowError
from .logutil import log_event

#: ``max_tokens`` sent with every Anthropic Messages request; the parameter
#: is required by the API and no per-entry override exists in models.yaml.
ANTHROPIC_MAX_TOKENS = 32768

#: Read/write/pool timeout (seconds) for the model transports; the agent
#: loop keeps its own per-request deadline on top of this guard.
_HTTP_TIMEOUT = 120.0

#: Connect timeout (seconds) for the model transports.
_HTTP_CONNECT_TIMEOUT = 30.0

#: OpenAI model id that needs ``reasoning_effort="none"`` on tool calls.
_REASONING_NONE_MODEL = "gpt-6-luna"

_UNKNOWN_PROTOCOL_MESSAGE = (
    "Set 'protocol' of the model entry to 'openai' or 'anthropic'."
)

_THINKING_MAPPINGS_PATH = Path(__file__).with_name("thinking_mappings.yaml")
_CACHED_THINKING_MAPPINGS: dict[str, Any] | None = None


# ---- stream events ------------------------------------------------------------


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
    """The neutral assistant message to append to session history."""

    message: Any


@dataclass(frozen=True)
class StreamDone:
    """The model finished this response."""


# ---- neutral conversation history ---------------------------------------------


@dataclass(frozen=True)
class TextPart:
    """Plain text content part in a user or assistant turn."""

    text: str
    type: str = "text"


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


NeutralPart = (
    TextPart
    | ThinkingPart
    | RedactedThinkingPart
    | OpaqueReasoningPart
    | ToolCallPart
    | ToolResultPart
)


@dataclass(frozen=True)
class NeutralMessage(Mapping[str, Any]):
    """Protocol-neutral conversation turn item.

    ``role`` is ``"user"``, ``"assistant"`` or ``"tool"``; ``parts`` holds
    the ordered content parts of the message. Implements :class:`Mapping`
    so callers or test doubles inspecting ``role`` / ``content`` /
    ``tool_calls`` / ``tool_call_id`` as a dictionary can read them
    directly while protocol adapters consume ``parts``.
    """

    role: str
    parts: tuple[NeutralPart, ...]

    def _as_dict(self) -> dict[str, Any]:
        if self.role == "user":
            text = "".join(p.text for p in self.parts if isinstance(p, TextPart))
            return {"role": "user", "content": text, "parts": self.parts}
        if self.role == "tool":
            first = next(
                (p for p in self.parts if isinstance(p, ToolResultPart)),
                ToolResultPart(call_id="", name="", content=""),
            )
            return {
                "role": "tool",
                "tool_call_id": first.call_id,
                "content": first.content,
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
    return NeutralMessage(role="user", parts=(TextPart(text=text),))


def neutral_tool_results(
    calls: Sequence[ToolCall | ToolCallInvalid],
    results: Sequence[dict[str, Any]],
) -> list[NeutralMessage]:
    """Build one neutral tool-result message per call in call order."""
    return [
        NeutralMessage(
            role="tool",
            parts=(
                ToolResultPart(
                    call_id=call.call_id,
                    name=call.name,
                    content=json.dumps(result),
                ),
            ),
        )
        for call, result in zip(calls, results, strict=True)
    ]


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
                        parts=(
                            ToolResultPart(
                                call_id=str(block.get("tool_use_id", "")),
                                name=str(block.get("name", "")),
                                content=str(block.get("content", "")),
                            ),
                        ),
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


# ---- data-driven thinking parameter translation -------------------------------


def load_thinking_mappings(path: Path | None = None) -> dict[str, Any]:
    """Load the thinking-parameter translation table from YAML data."""
    global _CACHED_THINKING_MAPPINGS
    if path is None and _CACHED_THINKING_MAPPINGS is not None:
        return _CACHED_THINKING_MAPPINGS
    target = path if path is not None else _THINKING_MAPPINGS_PATH
    loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    table = dict(loaded) if isinstance(loaded, Mapping) else {}
    if path is None:
        _CACHED_THINKING_MAPPINGS = table
    return table


def _set_dotted_path(target: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Set ``path`` (dotted keys create nested dicts) to ``value`` in ``target``."""
    segments = [seg for seg in path.split(".") if seg]
    if not segments:
        return target
    cursor = target
    for seg in segments[:-1]:
        existing = cursor.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            cursor[seg] = existing
        cursor = existing
    cursor[segments[-1]] = value
    return target


def _substitute_template(template: Any, value: Any) -> Any:
    if template == "$value":
        return value
    if isinstance(template, Mapping):
        return {k: _substitute_template(v, value) for k, v in template.items()}
    if isinstance(template, list):
        return [_substitute_template(item, value) for item in template]
    return copy.deepcopy(template)


def _apply_param_rule(rule: Mapping[str, Any], value: Any) -> dict[str, Any]:
    template = rule.get("template")
    if isinstance(template, Mapping):
        return _substitute_template(template, value)
    param = rule.get("param")
    if isinstance(param, str) and param:
        return _set_dotted_path({}, param, value)
    return {}


def translate_thinking_params(
    entry: ModelEntry,
    tool_schemas: Sequence[Mapping[str, Any]],
    thinking: ThinkingChoice | None,
    *,
    mappings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate ``thinking`` into request body fields purely from mapping data.

    Resolution order:
    1. Built-in provider → mode lookup in ``thinking_mappings.yaml`` (defaulting
       to ``anthropic_default`` for ``anthropic`` protocol entries or
       ``default_mode`` for ``openai`` protocol entries).
    2. Per-provider and per-model ``thinking_params`` overrides from
       ``models.yaml`` (stored on :attr:`ModelEntry.thinking_params`).
    """
    if thinking is None:
        if (
            entry.protocol == "openai"
            and entry.model == _REASONING_NONE_MODEL
            and tool_schemas
        ):
            return {"reasoning_effort": "none"}
        return {}

    table = mappings if mappings is not None else load_thinking_mappings()
    modes = table.get("modes")
    modes = modes if isinstance(modes, Mapping) else {}
    providers = table.get("providers")
    providers = providers if isinstance(providers, Mapping) else {}
    fallback_mode = (
        "anthropic_default"
        if entry.protocol == "anthropic"
        else str(table.get("default_mode") or "passthrough")
    )
    mode_name = (
        "anthropic_default"
        if entry.protocol == "anthropic"
        else str(providers.get(entry.provider) or fallback_mode)
    )

    override = entry.thinking_params
    if isinstance(override, str):
        override = {"mode": override}
    if isinstance(override, Mapping) and isinstance(override.get("mode"), str):
        mode_name = override["mode"]

    base_mode = modes.get(mode_name)
    if not isinstance(base_mode, Mapping):
        base_mode = modes.get(fallback_mode)
    rules: dict[str, Any] = dict(base_mode) if isinstance(base_mode, Mapping) else {}

    if isinstance(override, Mapping):
        for key in ("effort", "toggle", "budget"):
            if key in override:
                rules[key] = override[key]
            elif key == "budget" and "budget_tokens" in override:
                rules["budget"] = override["budget_tokens"]

    rule = rules.get(thinking.kind)
    if rule is None or rule is False:
        return {}
    if isinstance(rule, str):
        rule = {"param": rule}
    if not isinstance(rule, Mapping):
        return {}

    if thinking.kind == "effort":
        if not thinking.effort:
            return {}
        val: Any = thinking.effort
        value_map = rule.get("values")
        if isinstance(value_map, Mapping):
            val = value_map.get(val, val)
        return _apply_param_rule(rule, val)

    if thinking.kind == "toggle":
        if thinking.enabled is None:
            return {}
        branch_key = "on" if thinking.enabled else "off"
        bool_key = True if thinking.enabled else False
        has_branch = branch_key in rule or bool_key in rule
        branch_val = (
            rule[branch_key]
            if branch_key in rule
            else (rule[bool_key] if bool_key in rule else thinking.enabled)
        )
        param = rule.get("param")
        if isinstance(param, str) and param:
            if has_branch and branch_val is None:
                return {}
            return _set_dotted_path({}, param, branch_val)
        if has_branch and isinstance(branch_val, Mapping):
            return copy.deepcopy(dict(branch_val))
        return {}

    if thinking.kind == "budget":
        if not thinking.budget_tokens:
            return {}
        budget = int(thinking.budget_tokens)
        cap = rule.get("max")
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            budget = min(budget, cap)
        return _apply_param_rule(rule, budget)

    return {}


# ---- SDK client seams ---------------------------------------------------------


def _anthropic_base_url(base_url: str) -> str:
    """Normalize an Anthropic base URL for the official ``anthropic`` SDK.

    The SDK appends ``/v1/messages`` and ``/v1/models`` itself, so a trailing
    ``/v1`` (as listed by models.dev for some Anthropic-compatible endpoints)
    is stripped to avoid ``/v1/v1/...``.
    """
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[: -len("/v1")]
    return cleaned


def _resolve_headers(entry: ModelEntry, api_key: str) -> dict[str, str] | None:
    """Resolve per-entry HTTP header overrides, substituting ``{api_key}`` / ``$api_key``."""
    if not entry.headers:
        return None
    return {
        key: value.replace("{api_key}", api_key).replace("$api_key", api_key)
        for key, value in entry.headers.items()
    }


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


def _anthropic_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``anthropic`` SDK client for Messages requests.

    Module-level seam so tests inject a client bound to a scripted
    ``httpx2`` transport. Retries stay off (``max_retries=0``).
    """
    import httpx2
    from anthropic import AsyncAnthropic

    return AsyncAnthropic(
        base_url=_anthropic_base_url(base_url),
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_HTTP_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT),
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


async def _aclose_quietly(resource: Any) -> None:
    """Close a stream or SDK client without raising."""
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


def _provider_error_type(err: BaseException) -> str | None:
    """Extract the structured error ``type`` from an SDK exception body, if any."""
    body = getattr(err, "body", None)
    if isinstance(body, Mapping):
        error = body.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("type"), str):
            return error["type"]
        if isinstance(body.get("type"), str) and body.get("type") != "error":
            return body["type"]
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
    error_type = _provider_error_type(err)
    log_event(
        "agent_model_error",
        protocol=protocol,
        provider=provider,
        status_code=status,
        category=error_type or type(err).__name__,
    )
    if status in (401, 403) or error_type == "authentication_error":
        label = f"HTTP {status}" if status in (401, 403) else f"error type {error_type}"
        return SnowError(
            "model_auth_failed",
            f"The {provider} endpoint rejected the credentials"
            f" ({label}) for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    if status == 429 or error_type == "rate_limit_error":
        return SnowError(
            "model_rate_limited",
            f"The {provider} endpoint returned HTTP 429 (rate limited)"
            f" for model {entry.id!r}.",
            next_steps=("Retry after a short wait, or switch to another model.",),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    next_step = (
        (
            "Verify the model id and base_url of the model entry in the"
            " models.yaml file, then retry."
        )
        if status == 404 or error_type == "not_found_error"
        else (
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists."
        )
    )
    return SnowError(
        "model_request_failed",
        f"The request to the {provider} endpoint for model {entry.id!r} failed"
        + (f" (HTTP {status})." if status is not None else "."),
        next_steps=(next_step,),
        details={"model_id": entry.id, "provider": provider, "status_code": status},
    )


def _stream_interrupted(entry: ModelEntry) -> SnowError:
    return SnowError(
        "model_stream_interrupted",
        f"The response stream of model {entry.id!r} ended before the"
        " provider reported completion.",
        next_steps=(
            "Retry the task; repeated interruptions suggest a"
            " connectivity or endpoint problem.",
        ),
        details={"model_id": entry.id, "provider": entry.provider},
    )


class ModelAdapter:
    """Base class for protocol adapters.

    The session maintains a single protocol-neutral history of
    :class:`NeutralMessage` items; each adapter translates between that
    neutral history and its protocol-native wire messages via
    :meth:`encode_history` and :meth:`decode_message`.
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

    def user_message(self, text: str) -> NeutralMessage:
        """Build a neutral user message for ``text``."""
        return neutral_user_message(text)

    def tool_results_message(
        self,
        calls: Sequence[ToolCall | ToolCallInvalid],
        results: Sequence[dict[str, Any]],
    ) -> list[NeutralMessage]:
        """Build neutral tool-result messages pairing every call id with its result."""
        return neutral_tool_results(calls, results)

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize neutral history into protocol-native request messages."""
        raise NotImplementedError

    def decode_message(
        self, message: NeutralMessage | Mapping[str, Any]
    ) -> list[NeutralMessage]:
        """Deserialize a protocol-native message into neutral messages."""
        return normalize_neutral_message(message)

    def stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        """Run one model response; yields neutral events, raises SnowError."""
        raise NotImplementedError


# ---- OpenAI Chat Completions ---------------------------------------------------


class OpenAIModelAdapter(ModelAdapter):
    """OpenAI Chat Completions adapter over the official ``openai`` SDK.

    The SDK client posts to ``<base_url>/chat/completions`` with the
    configured model id. Neutral history is encoded to OpenAI chat messages
    on each request: user text becomes ``role="user"``, assistant text and
    tool calls become ``role="assistant"`` (reasoning/thinking parts stay in
    neutral history as opaque context and are omitted from OpenAI wire
    messages), and tool results become ``role="tool"`` messages with
    ``tool_call_id``. Thinking intensities translate via
    :func:`translate_thinking_params`.
    """

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        neutral: list[NeutralMessage] = []
        for item in history:
            neutral.extend(normalize_neutral_message(item))

        out: list[dict[str, Any]] = []
        for msg in neutral:
            if msg.role == "user":
                text = "".join(p.text for p in msg.parts if isinstance(p, TextPart))
                out.append({"role": "user", "content": text})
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
                out.append(wire)
            elif msg.role == "tool":
                for p in msg.parts:
                    if isinstance(p, ToolResultPart):
                        out.append(
                            {
                                "role": "tool",
                                "tool_call_id": p.call_id,
                                "content": p.content,
                            }
                        )
        return out

    async def stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        tool_schemas = _openai_tools(tools)
        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "messages": self.encode_history(history),
            "stream": True,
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
        extra_headers = _resolve_headers(self._entry, api_key)
        if extra_headers:
            request_kwargs["extra_headers"] = extra_headers
        log_event(
            "agent_model_request", protocol="openai", provider=self._entry.provider
        )
        aggregator = _OpenAICallAggregator()
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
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
                reasoning_chunk = (
                    getattr(delta, "reasoning_content", None)
                    if delta is not None
                    else None
                )
                if isinstance(reasoning_chunk, str) and reasoning_chunk:
                    reasoning_parts.append(reasoning_chunk)
                    # Display-only: the ThinkingPart below is assembled from
                    # reasoning_parts, so the reply text stays separate.
                    yield ThinkingDelta(reasoning_chunk)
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

        neutral_parts: list[NeutralPart] = []
        if reasoning_parts:
            neutral_parts.append(
                ThinkingPart(thinking="".join(reasoning_parts), signature=None)
            )
        joined_text = "".join(text_parts)
        if joined_text:
            neutral_parts.append(TextPart(text=joined_text))
        calls = aggregator.finish()
        parsed_events: list[ToolCall | ToolCallInvalid] = []
        for call in calls:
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


# ---- Anthropic Messages (official anthropic SDK) ------------------------------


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
    ``user`` message of ``tool_result`` blocks in call order.
    """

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
                    {"type": "text", "text": p.text}
                    for p in msg.parts
                    if isinstance(p, TextPart)
                ]
                out.append(
                    {
                        "role": "user",
                        "content": blocks or [{"type": "text", "text": ""}],
                    }
                )
            elif msg.role == "assistant":
                blocks = []
                for p in msg.parts:
                    if isinstance(p, ThinkingPart):
                        # Anthropic requires a valid signature on replayed thinking blocks;
                        # unsigned thinking traces from other protocols are omitted on wire.
                        if p.signature:
                            blocks.append(
                                {
                                    "type": "thinking",
                                    "thinking": p.thinking,
                                    "signature": p.signature,
                                }
                            )
                    elif isinstance(p, RedactedThinkingPart):
                        blocks.append({"type": "redacted_thinking", "data": p.data})
                    elif isinstance(p, OpaqueReasoningPart):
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
                                "input": (
                                    p.arguments
                                    if isinstance(p.arguments, dict)
                                    else {}
                                ),
                            }
                        )
                out.append(
                    {
                        "role": "assistant",
                        "content": blocks or [{"type": "text", "text": ""}],
                    }
                )
            elif msg.role == "tool":
                result_blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": p.call_id,
                        "content": p.content,
                    }
                    for p in msg.parts
                    if isinstance(p, ToolResultPart)
                ]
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

    async def stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: list[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        from anthropic.lib.streaming._messages import accumulate_event
        from anthropic.types.parsed_message import ParsedMessage

        request_kwargs: dict[str, Any] = {
            "model": self._entry.model,
            "messages": self.encode_history(history),
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "stream": True,
        }
        tool_schemas = _anthropic_tools(tools)
        if tool_schemas:
            request_kwargs["tools"] = tool_schemas
        translated = translate_thinking_params(
            self._entry, tool_schemas or (), thinking
        )
        extra_body = dict(translated)
        thinking_body = extra_body.pop("thinking", None)
        if thinking_body is not None:
            request_kwargs["thinking"] = thinking_body
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        extra_headers = _resolve_headers(self._entry, api_key)
        if extra_headers:
            request_kwargs["extra_headers"] = extra_headers

        log_event(
            "agent_model_request", protocol="anthropic", provider=self._entry.provider
        )
        client = _anthropic_sdk_client(self._entry.base_url, api_key)
        sdk_stream: Any = None
        snapshot: Any = None
        json_bufs: dict[int, bytes] = {}
        started_indices: set[int] = set()
        raw_tool_json: dict[int, str] = {}
        invalid_tool_indices: set[int] = set()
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
                elif event_type == "content_block_start":
                    if snapshot is None:
                        snapshot = ParsedMessage.construct(
                            role="assistant", content=[]
                        )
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
                        prev_sig = (
                            getattr(snapshot.content[event.index], "signature", None)
                            or ""
                        )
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
                    if getattr(block, "type", None) == "tool_use":
                        raw = raw_tool_json.get(event.index, "")
                        try:
                            arguments = json.loads(raw) if raw.strip() else {}
                        except ValueError:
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

        neutral_parts = _anthropic_snapshot_to_parts(
            snapshot, raw_tool_json, invalid_tool_indices
        )
        yield AssistantDone(NeutralMessage(role="assistant", parts=neutral_parts))
        yield StreamDone()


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
            parts.append(
                RedactedThinkingPart(data=str(getattr(block, "data", "") or ""))
            )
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
