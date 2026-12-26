"""Shared protocol adapter contract for neutral conversation history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from .agent_images import ImagePart
from .agent_models import ModelEntry, ThinkingChoice
from .agent_tool_params import canonical_event
from .agent_tool_text import request_tool_text, tool_result_failed
from .errors import SnowError
from .logutil import log_event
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
    ToolResultPart,
    neutral_tool_results,
    neutral_user_message,
    normalize_neutral_message,
)
from .model_transport import prepare_model_sdk


class ModelAdapter:
    """Base class for protocol adapters.

    The session maintains a single protocol-neutral history of
    :class:`NeutralMessage` items; each adapter translates between that
    neutral history and its protocol-native wire messages via
    :meth:`encode_history` and :meth:`decode_message`.
    """

    wire_api: str

    def __init__(self, entry: ModelEntry, session_id: str | None = None) -> None:
        self._entry = entry
        self._session_id = session_id
        # Local model aliases can be rebound. Bind to the actual route, without
        # persisting URLs (which may contain credentials) or key material.
        route = (self.wire_api, entry.provider, entry.base_url.rstrip("/"), entry.model)
        self._reasoning_source = hashlib.sha256(json.dumps(route).encode()).hexdigest()

    def _assistant_message(self, parts: Sequence[NeutralPart]) -> NeutralMessage:
        reasoning = (ThinkingPart, RedactedThinkingPart, OpaqueReasoningPart)
        has_state = any(
            isinstance(p, reasoning) or (isinstance(p, TextPart) and p.phase) for p in parts
        )
        return NeutralMessage(
            "assistant", tuple(parts),
            reasoning_source=self._reasoning_source if has_state else None,
        )

    @property
    def entry(self) -> ModelEntry:
        """The model entry this adapter was built for."""
        return self._entry

    @property
    def session_id(self) -> str | None:
        """The stable loop-session id sent to gateways that require one."""
        return self._session_id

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

    def tool_result_content(self, part: ToolResultPart) -> str:
        """The text the model receives for one stored tool result.

        The session stores each result as its envelope; the workspace tools'
        and WebFetch's envelopes become plain text here
        (:mod:`~snow_agent.core.agent_tool_text`).
        """
        return request_tool_text(part)

    def tool_result_failed(self, part: ToolResultPart) -> bool:
        """Whether a stored tool result is a failure, for protocols that flag one."""
        return tool_result_failed(part.content)

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize neutral history into protocol-native request messages."""
        raise NotImplementedError

    def decode_message(self, message: NeutralMessage | Mapping[str, Any]) -> list[NeutralMessage]:
        """Deserialize a protocol-native message into neutral messages."""
        return normalize_neutral_message(message)

    async def stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: Sequence[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ThinkingEnded | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        """Run one model response; yields neutral events, raises SnowError.

        Tool names arrive in their declared spelling whatever the model
        wrote (:func:`~snow_agent.core.agent_tool_params.canonical_tool_name`),
        so the history, the turn events and the tools all see one name.
        """
        try:
            await prepare_model_sdk(self.protocol)
            async for event in self._stream(history, tools, api_key, thinking=thinking):
                if isinstance(event, StreamDone):
                    log_event("agent_model_response", wire_api=self.wire_api, **event.diagnostics())
                yield canonical_event(event)
        except SnowError as err:
            if (
                err.code == "model_request_failed"
                and err.details.get("status_code") in (400, 413, 422)
                and any(
                    isinstance(part, ImagePart)
                    for message in history for part in message.get("parts", ())
                )
            ):
                err.next_steps = (
                    "This request includes images. Check the image size and count limits"
                    " or switch to a model that accepts image input.",
                )
            raise

    async def _stream(
        self,
        history: Sequence[NeutralMessage | Mapping[str, Any]],
        tools: Sequence[dict],
        api_key: str,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> AsyncIterator[
        TextDelta | ThinkingDelta | ThinkingEnded | ToolCall | ToolCallInvalid | AssistantDone | StreamDone
    ]:
        """The protocol's own response stream; raises SnowError."""
        raise NotImplementedError
