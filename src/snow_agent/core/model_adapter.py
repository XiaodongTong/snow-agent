"""Public model adapter factory and protocol-neutral compatibility exports."""

from __future__ import annotations

from .agent_models import ModelEntry
from .agent_usage import ContextUsageSnapshot as ContextUsageSnapshot
from .agent_usage import SessionUsageTracker as SessionUsageTracker
from .agent_usage import TokenUsage as TokenUsage
from .agent_usage import usage_to_dict as usage_to_dict
from .errors import SnowError
from .model_adapter_base import ModelAdapter as ModelAdapter
from .model_anthropic import ANTHROPIC_MAX_TOKENS as ANTHROPIC_MAX_TOKENS
from .model_anthropic import AnthropicModelAdapter as AnthropicModelAdapter
from .model_messages import AssistantDone as AssistantDone
from .model_messages import NeutralMessage as NeutralMessage
from .model_messages import NeutralPart as NeutralPart
from .model_messages import OpaqueReasoningPart as OpaqueReasoningPart
from .model_messages import RedactedThinkingPart as RedactedThinkingPart
from .model_messages import StreamDone as StreamDone
from .model_messages import TextDelta as TextDelta
from .model_messages import TextPart as TextPart
from .model_messages import ThinkingDelta as ThinkingDelta
from .model_messages import ThinkingEnded as ThinkingEnded
from .model_messages import ThinkingPart as ThinkingPart
from .model_messages import ToolCall as ToolCall
from .model_messages import ToolCallInvalid as ToolCallInvalid
from .model_messages import ToolCallPart as ToolCallPart
from .model_messages import ToolResultPart as ToolResultPart
from .model_messages import neutral_tool_results as neutral_tool_results
from .model_messages import neutral_user_message as neutral_user_message
from .model_messages import normalize_neutral_message as normalize_neutral_message
from .model_openai import OpenAIModelAdapter as OpenAIModelAdapter
from .model_openai_responses import OpenAIResponsesModelAdapter as OpenAIResponsesModelAdapter
from .model_openai_responses import uses_responses_api as uses_responses_api
from .model_thinking import load_thinking_mappings as load_thinking_mappings
from .model_thinking import translate_thinking_params as translate_thinking_params
from .model_transport import _anthropic_base_url as _anthropic_base_url

_UNKNOWN_PROTOCOL_MESSAGE = (
    "Set 'protocol' of the model entry to 'openai' or 'anthropic'."
)


def build_adapter(entry: ModelEntry, session_id: str | None = None) -> ModelAdapter:
    """Build the protocol adapter for ``entry``; unknown protocols fail.

    An ``openai`` entry pointing at a bundled endpoint served through the
    Responses API gets the Responses adapter; every other ``openai`` entry
    stays on Chat Completions. ``session_id`` is the loop session's stable
    conversation id, sent to gateways that require one (OpenCode).
    """
    if entry.protocol == "openai":
        if uses_responses_api(entry):
            return OpenAIResponsesModelAdapter(entry, session_id)
        return OpenAIModelAdapter(entry, session_id)
    if entry.protocol == "anthropic":
        return AnthropicModelAdapter(entry, session_id)
    raise SnowError(
        "model_protocol_unsupported",
        f"Model entry {entry.id!r} uses unsupported protocol {entry.protocol!r}.",
        next_steps=(_UNKNOWN_PROTOCOL_MESSAGE,),
        details={"model_id": entry.id, "protocol": entry.protocol},
    )
