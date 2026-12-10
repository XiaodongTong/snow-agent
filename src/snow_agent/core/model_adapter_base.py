"""Shared protocol adapter contract for neutral conversation history."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from .agent_models import ModelEntry, ThinkingChoice
from .model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCallInvalid,
    neutral_tool_results,
    neutral_user_message,
    normalize_neutral_message,
)


class ModelAdapter:
    """Base class for protocol adapters.

    The session maintains a single protocol-neutral history of
    :class:`NeutralMessage` items; each adapter translates between that
    neutral history and its protocol-native wire messages via
    :meth:`encode_history` and :meth:`decode_message`.
    """

    def __init__(self, entry: ModelEntry, session_id: str | None = None) -> None:
        self._entry = entry
        self._session_id = session_id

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

    def encode_history(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize neutral history into protocol-native request messages."""
        raise NotImplementedError

    def decode_message(self, message: NeutralMessage | Mapping[str, Any]) -> list[NeutralMessage]:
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
