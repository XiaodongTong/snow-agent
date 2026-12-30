"""Lossless codec between built-in agent session rows and neutral messages.

Serializes :class:`~snow_agent.core.model_messages.NeutralMessage` /
``NeutralPart`` values and :class:`~snow_agent.core.agent_models.ThinkingChoice`
into compact UTF-8 JSON and back, with strict field and version validation:
a damaged record raises ``session_corrupt`` instead of being silently
dropped, and an unknown higher payload version raises
``session_store_version_too_new``. The round trip is lossless for every
JSON-representable message, so Anthropic signatures / redacted blocks and
OpenAI raw tool-call arguments survive persistence byte-for-byte.

This module is independent: it never imports adapters, Textual or the SDKs.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict, fields
from typing import Any

from markdown_it import MarkdownIt

from .agent_images import ImagePart
from .agent_models import ThinkingChoice
from .agent_progress_state import ProgressSnapshot
from .errors import SnowError
from .model_messages import (
    NeutralMessage,
    NeutralPart,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    RequestMetrics,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
)

#: Payload layout version of session JSONL records.
PAYLOAD_VERSION = 1

#: Built-in agent session ids: ``s-`` plus 16 lowercase hex digits. The
#: format doubles as lock-file-name sanitation (no separators, no ``..``).
SESSION_ID_RE = re.compile(r"^s-[0-9a-f]{16}$")

#: Persisted Buddy thread ids: ``b-`` plus 16 lowercase hex digits.
BUDDY_ID_RE = re.compile(r"^b-[0-9a-f]{16}$")

#: Display caps for derived session metadata (Unicode characters).
MAX_TITLE_CHARS = 80
MAX_SUMMARY_CHARS = 160
MAX_PREVIEW_CHARS = 200

_ROLES = ("user", "assistant", "tool")


def new_session_id() -> str:
    """A fresh random session id in the documented ``s-<16 hex>`` format."""
    return "s-" + secrets.token_hex(8)


def new_buddy_id() -> str:
    """A fresh random Buddy thread id in the ``b-<16 hex>`` format."""
    return "b-" + secrets.token_hex(8)


def validate_session_id(value: Any) -> str:
    """Return ``value`` when it is a well-formed session id.

    Malformed values raise ``session_not_found`` (never ``invalid``-shaped
    path material reaches a lock file name).
    """
    if not isinstance(value, str) or SESSION_ID_RE.match(value) is None:
        raise SnowError(
            "session_not_found",
            f"Session id {value!r} is not a valid built-in agent session id.",
            next_steps=(
                "Run 'snow-agent agent sessions list' to see saved sessions.",
            ),
            details={"session_id": value if isinstance(value, str) else None},
        )
    return value


def validate_buddy_id(value: Any) -> str:
    """Return ``value`` when it is a well-formed Buddy thread id."""
    if not isinstance(value, str) or BUDDY_ID_RE.match(value) is None:
        raise SnowError(
            "session_not_found",
            f"Buddy id {value!r} is not a valid built-in Buddy thread id.",
            details={"buddy_id": value if isinstance(value, str) else None},
        )
    return value


def _corrupt(message: str, *, session_id: str | None = None) -> SnowError:
    details: dict[str, Any] = {}
    if session_id is not None:
        details["session_id"] = session_id
    return SnowError(
        "session_corrupt",
        message,
        next_steps=(
            "Inspect or remove the damaged session with"
            " 'snow-agent agent sessions delete <id>', or start a new session.",
        ),
        details=details,
    )


# ---- NeutralPart / NeutralMessage ---------------------------------------------


def serialize_part(part: NeutralPart) -> dict[str, Any]:
    """One neutral part as its canonical JSON mapping (no version field)."""
    if isinstance(part, ImagePart):
        return {
            "type": "image", "number": part.number,
            "media_type": part.media_type, "data": part.data,
        }
    if isinstance(part, TextPart):
        if not isinstance(part.text, str):
            raise _corrupt("TextPart.text must be a string.")
        text = {"type": "text", "text": part.text}
        if part.phase is not None:
            text["phase"] = part.phase
        return text
    if isinstance(part, ThinkingPart):
        if not isinstance(part.thinking, str):
            raise _corrupt("ThinkingPart.thinking must be a string.")
        if part.signature is not None and not isinstance(part.signature, str):
            raise _corrupt("ThinkingPart.signature must be a string or null.")
        return {
            "type": "thinking",
            "thinking": part.thinking,
            "signature": part.signature,
        }
    if isinstance(part, RedactedThinkingPart):
        if not isinstance(part.data, str):
            raise _corrupt("RedactedThinkingPart.data must be a string.")
        return {"type": "redacted_thinking", "data": part.data}
    if isinstance(part, OpaqueReasoningPart):
        if not isinstance(part.data, dict):
            raise _corrupt("OpaqueReasoningPart.data must be a JSON object.")
        if part.protocol is not None and not isinstance(part.protocol, str):
            raise _corrupt("OpaqueReasoningPart.protocol must be a string or null.")
        return {
            "type": "opaque_reasoning",
            "data": part.data,
            "protocol": part.protocol,
        }
    if isinstance(part, ToolCallPart):
        if not isinstance(part.call_id, str) or not isinstance(part.name, str):
            raise _corrupt("ToolCallPart.call_id and name must be strings.")
        if not isinstance(part.raw_args, str):
            raise _corrupt("ToolCallPart.raw_args must be a string.")
        if part.arguments is not None and not isinstance(part.arguments, dict):
            raise _corrupt("ToolCallPart.arguments must be an object or null.")
        return {
            "type": "tool_call",
            "call_id": part.call_id,
            "name": part.name,
            "arguments": part.arguments,
            "raw_args": part.raw_args,
        }
    if isinstance(part, ToolResultPart):
        if (
            not isinstance(part.call_id, str)
            or not isinstance(part.name, str)
            or not isinstance(part.content, str)
        ):
            raise _corrupt("ToolResultPart fields call_id, name and content must be strings.")
        doc: dict[str, Any] = {
            "type": "tool_result",
            "call_id": part.call_id,
            "name": part.name,
            "content": part.content,
        }
        if part.images:
            if not all(isinstance(image, ImagePart) for image in part.images):
                raise _corrupt("ToolResultPart.images must contain ImagePart values.")
            doc["images"] = [serialize_part(image) for image in part.images]
        return doc
    raise _corrupt(f"Unknown neutral part type: {type(part).__name__}.")


def _require(doc: dict[str, Any], key: str, types: tuple[type, ...], what: str) -> Any:
    value = doc.get(key)
    if not isinstance(value, types):
        raise _corrupt(f"{what} field {key!r} is missing or has the wrong type.")
    return value


def deserialize_part(doc: Any) -> NeutralPart:
    """One canonical part mapping back into its frozen ``NeutralPart``."""
    if not isinstance(doc, dict):
        raise _corrupt("A message part must be a JSON object.")
    ptype = doc.get("type")
    if ptype == "image":
        if doc.get("media_type") != "image/png":
            raise _corrupt("Unsupported image type.")
        try:
            return ImagePart(doc.get("number"), doc.get("data"))
        except ValueError as err:
            raise _corrupt("Invalid image attachment.") from err
    if ptype == "text":
        return TextPart(
            text=_require(doc, "text", (str,), "text part"),
            phase=_optional_str(doc, "phase", "text part"),
        )
    if ptype == "thinking":
        signature = doc.get("signature")
        if signature is not None and not isinstance(signature, str):
            raise _corrupt("thinking part signature must be a string or null.")
        return ThinkingPart(
            thinking=_require(doc, "thinking", (str,), "thinking part"),
            signature=signature,
        )
    if ptype == "redacted_thinking":
        return RedactedThinkingPart(data=_require(doc, "data", (str,), "redacted thinking part"))
    if ptype == "opaque_reasoning":
        protocol = doc.get("protocol")
        if protocol is not None and not isinstance(protocol, str):
            raise _corrupt("opaque reasoning protocol must be a string or null.")
        return OpaqueReasoningPart(
            data=_require(doc, "data", (dict,), "opaque reasoning part"),
            protocol=protocol,
        )
    if ptype == "tool_call":
        arguments = doc.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            raise _corrupt("tool call arguments must be an object or null.")
        return ToolCallPart(
            call_id=_require(doc, "call_id", (str,), "tool call part"),
            name=_require(doc, "name", (str,), "tool call part"),
            arguments=arguments,
            raw_args=_require(doc, "raw_args", (str,), "tool call part"),
        )
    if ptype == "tool_result":
        raw_images = doc.get("images")
        images: tuple[ImagePart, ...] = ()
        if raw_images is not None:
            if not isinstance(raw_images, list):
                raise _corrupt("tool result images must be a JSON array.")
            parsed_images: list[ImagePart] = []
            for item in raw_images:
                image = deserialize_part(item)
                if not isinstance(image, ImagePart):
                    raise _corrupt("tool result images must contain image parts.")
                parsed_images.append(image)
            images = tuple(parsed_images)
        return ToolResultPart(
            call_id=_require(doc, "call_id", (str,), "tool result part"),
            name=_require(doc, "name", (str,), "tool result part"),
            content=_require(doc, "content", (str,), "tool result part"),
            images=images,
        )
    raise _corrupt(f"Unknown message part type: {ptype!r}.")


def _request_metrics(data: object) -> RequestMetrics | None:
    """Accept only known numeric fields. Bad diagnostics must not block recovery."""
    if not isinstance(data, dict):
        return None
    values = {}
    for field in fields(RequestMetrics):
        value = data.get(field.name)
        if value is None and field.default is None:
            continue
        if type(value) is not int or value < 0:
            return None
        values[field.name] = value
    return RequestMetrics(**values)


def serialize_message(msg: NeutralMessage, *, include_metrics: bool = True) -> str:
    """One neutral message as compact JSON carrying ``PAYLOAD_VERSION``."""
    if not isinstance(msg, NeutralMessage):
        raise _corrupt("Only NeutralMessage values can be persisted.")
    if msg.role not in _ROLES:
        raise _corrupt(f"Neutral message role {msg.role!r} is not persistable.")
    if msg.role != "user" and any(isinstance(part, ImagePart) for part in msg.parts):
        raise _corrupt("Only user messages can contain images.")
    if msg.role != "tool" and any(
        isinstance(part, ToolResultPart) and part.images for part in msg.parts
    ):
        raise _corrupt("Only tool messages can contain tool result images.")
    doc = {
        "v": PAYLOAD_VERSION,
        "role": msg.role,
        "parts": [serialize_part(part) for part in msg.parts],
    }
    if msg.reasoning_source is not None:
        doc["reasoning_source"] = msg.reasoning_source
    if include_metrics and msg.role == "assistant" and msg.request_metrics is not None:
        doc["request_metrics"] = asdict(msg.request_metrics)
    if include_metrics and msg.progress is not None:
        doc["progress"] = asdict(msg.progress)
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))


def deserialize_message(raw: str, *, payload_version: int = PAYLOAD_VERSION) -> NeutralMessage:
    """One stored JSONL record back into a neutral message.

    ``payload_version`` is the column value; a stored version above the
    supported one (or a document ``v`` above it) raises
    ``session_store_version_too_new`` instead of guessing at the layout.
    """
    if payload_version > PAYLOAD_VERSION:
        raise SnowError(
            "session_store_version_too_new",
            f"The session message payload version {payload_version} is newer"
            f" than this build supports ({PAYLOAD_VERSION}).",
            next_steps=(
                "Upgrade snow-agent to a build that supports this session"
                " store schema.",
            ),
        )
    try:
        doc = json.loads(raw)
    except ValueError as err:
        raise _corrupt(f"Stored message JSON could not be parsed: {err}") from err
    if not isinstance(doc, dict):
        raise _corrupt("A stored message must be a JSON object.")
    version = doc.get("v")
    if not isinstance(version, int) or isinstance(version, bool):
        raise _corrupt("A stored message is missing its payload version.")
    if version > PAYLOAD_VERSION:
        raise SnowError(
            "session_store_version_too_new",
            f"The session message payload version {version} is newer than"
            f" this build supports ({PAYLOAD_VERSION}).",
            next_steps=(
                "Upgrade snow-agent to a build that supports this session"
                " store schema.",
            ),
        )
    role = doc.get("role")
    if role not in _ROLES:
        raise _corrupt(f"Stored message role {role!r} is not a neutral role.")
    parts_field = doc.get("parts")
    if not isinstance(parts_field, list):
        raise _corrupt("Stored message parts must be a JSON array.")
    parts = tuple(deserialize_part(part) for part in parts_field)
    if role != "user" and any(isinstance(part, ImagePart) for part in parts):
        raise _corrupt("Only user messages can contain images.")
    if role != "tool" and any(
        isinstance(part, ToolResultPart) and part.images for part in parts
    ):
        raise _corrupt("Only tool messages can contain tool result images.")
    return NeutralMessage(
        role=role, parts=parts, reasoning_source=_optional_str(doc, "reasoning_source", "message"),
        progress=ProgressSnapshot.decode(doc.get("progress")),
        request_metrics=(
            _request_metrics(doc.get("request_metrics")) if role == "assistant" else None
        ),
    )


def message_to_public_dict(msg: NeutralMessage) -> dict[str, Any]:
    """The canonical JSON view for ``agent sessions show --messages``."""
    if not isinstance(msg, NeutralMessage):
        raise _corrupt("Only NeutralMessage values can be rendered.")
    parts = []
    for part in msg.parts:
        if isinstance(part, OpaqueReasoningPart) and part.protocol in (
            "responses", "chat_completions",
        ):
            continue
        if isinstance(part, ImagePart):
            parts.append({"type": "image", "media_type": part.media_type, "label": part.label})
            continue
        if isinstance(part, ToolResultPart):
            data = {
                "type": "tool_result",
                "call_id": part.call_id,
                "name": part.name,
                "content": part.content,
            }
            if part.images:
                data["images"] = [
                    {
                        "type": "image",
                        "media_type": image.media_type,
                        "label": image.label,
                        "width": image.width,
                        "height": image.height,
                        "bytes": image.size_bytes,
                    }
                    for image in part.images
                ]
            parts.append(data)
            continue
        data = serialize_part(part)
        data.pop("phase", None)
        parts.append(data)
    result = {"role": msg.role, "parts": parts}
    if msg.role == "assistant" and msg.request_metrics is not None:
        result["request_metrics"] = asdict(msg.request_metrics)
    if msg.progress is not None:
        result["progress"] = msg.progress.public()
    return result


# ---- ThinkingChoice -------------------------------------------------------------


def serialize_thinking(thinking: ThinkingChoice | None) -> str | None:
    """A thinking choice as compact JSON, or ``None`` unchanged."""
    if thinking is None:
        return None
    if not isinstance(thinking, ThinkingChoice):
        raise _corrupt("Only ThinkingChoice values can be persisted as thinking.")
    doc = {
        "v": PAYLOAD_VERSION,
        "label": thinking.label,
        "kind": thinking.kind,
        "effort": thinking.effort,
        "enabled": thinking.enabled,
        "budget_tokens": thinking.budget_tokens,
    }
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))


def _optional_str(doc: dict[str, Any], key: str, what: str) -> str | None:
    value = doc.get(key)
    if value is not None and not isinstance(value, str):
        raise _corrupt(f"{what} field {key!r} must be a string or null.")
    return value


def deserialize_thinking(raw: str | None) -> ThinkingChoice | None:
    """A stored ``thinking_json`` value back into a thinking choice."""
    if raw is None:
        return None
    try:
        doc = json.loads(raw)
    except ValueError as err:
        raise _corrupt(f"Stored thinking JSON could not be parsed: {err}") from err
    if not isinstance(doc, dict):
        raise _corrupt("Stored thinking must be a JSON object.")
    kind = doc.get("kind")
    if kind not in ("effort", "toggle", "budget"):
        raise _corrupt(f"Stored thinking kind {kind!r} is not supported.")
    label = _optional_str(doc, "label", "thinking")
    if label is None:
        raise _corrupt("Stored thinking is missing its label.")
    enabled = doc.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise _corrupt("Stored thinking enabled must be a boolean or null.")
    budget_tokens = doc.get("budget_tokens")
    if budget_tokens is not None and (
        not isinstance(budget_tokens, int) or isinstance(budget_tokens, bool)
    ):
        raise _corrupt("Stored thinking budget_tokens must be an integer or null.")
    return ThinkingChoice(
        label=label,
        kind=kind,
        effort=_optional_str(doc, "effort", "thinking"),
        enabled=enabled,
        budget_tokens=budget_tokens,
    )


def thinking_to_public_dict(thinking: ThinkingChoice | None) -> dict[str, Any] | None:
    """The version-less thinking view for JSON command output."""
    if thinking is None:
        return None
    if not isinstance(thinking, ThinkingChoice):
        raise _corrupt("Only ThinkingChoice values can be rendered as thinking.")
    return {
        "label": thinking.label,
        "kind": thinking.kind,
        "effort": thinking.effort,
        "enabled": thinking.enabled,
        "budget_tokens": thinking.budget_tokens,
    }


# ---- derived metadata ------------------------------------------------------------


_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _one_line(text: str, limit: int) -> str:
    """Clip the visible text in reading order, keeping words across breaks separate."""
    blocks = []
    for block in _MARKDOWN.parse(text):
        if block.type == "inline":
            inline = "".join(
                " " if part.type in ("softbreak", "hardbreak") else part.content
                for part in block.children or ()
            )
            blocks.append(inline)
        elif block.content:
            blocks.append(block.content)
    collapsed = " ".join(" ".join(blocks).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def derive_session_title(user_text: str) -> str:
    """The session title from the first turn's user text (set once)."""
    return _one_line(user_text or "", MAX_TITLE_CHARS)


def derive_session_summary(reply_text: str, files: Any) -> str:
    """The per-turn summary line shown in listings, derived from the reply."""
    summary = _one_line(reply_text or "", MAX_SUMMARY_CHARS)
    if summary:
        return summary
    count = len(files) if files else 0
    if count:
        return f"<{count}> file(s) changed"
    return "(empty reply)"


def derive_turn_preview(text: str) -> str:
    """The stored single-line preview of one turn's user text or reply."""
    return _one_line(text or "", MAX_PREVIEW_CHARS)


def count_tool_calls(messages: Any) -> int:
    """Tool calls found in the assistant messages of one turn's delta."""
    total = 0
    for msg in messages or ():
        if isinstance(msg, NeutralMessage) and msg.role == "assistant":
            total += sum(1 for part in msg.parts if isinstance(part, ToolCallPart))
    return total
