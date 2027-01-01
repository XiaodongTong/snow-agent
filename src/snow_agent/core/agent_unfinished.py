"""Recoverable, uncommitted turn deltas and their public summaries."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from .agent_models import ThinkingChoice
from .agent_recovery import PendingRequest, decode_request_data, request_data
from .agent_session_codec import (
    count_tool_calls,
    derive_turn_preview,
    deserialize_thinking,
    serialize_thinking,
)
from .errors import SnowError

_STATES = {"running", "cancelled", "failed", "interrupted", "limit_cancelled"}


@dataclass(frozen=True)
class UnfinishedTurn:
    state: str
    request: PendingRequest
    model_id: str
    thinking: ThinkingChoice | None
    error_code: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def public(self) -> dict[str, Any]:
        """Keep private reasoning, tool results and image payloads out of previews."""
        return {
            "state": self.state,
            "user_preview": derive_turn_preview(self.request.user_text),
            "reply_preview": derive_turn_preview(self.request.latest_reply()),
            "tool_call_count": count_tool_calls(self.request.messages),
            "files": [asdict(file) for file in self.request.files],
            **({"files_incomplete": True} if self.request.files_incomplete else {}),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            **({"error_code": self.error_code} if self.error_code else {}),
        }

    def encode(self) -> str:
        if self.state not in _STATES or self.request.recovery is not None:
            raise SnowError("session_corrupt", "Invalid unfinished turn state.")
        thinking = serialize_thinking(self.thinking)
        return json.dumps({
            **request_data(self.request),
            "model_id": self.model_id,
            "thinking": json.loads(thinking) if thinking else None,
            "error_code": self.error_code,
        }, ensure_ascii=False, separators=(",", ":"))


def read_unfinished(conn: sqlite3.Connection, session_id: str) -> UnfinishedTurn | None:
    row = conn.execute(
        "SELECT * FROM session_unfinished_turns WHERE session_id=?", (session_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row["payload_json"])
        error = data.get("error_code")
        if row["state"] not in _STATES or not isinstance(data["model_id"], str):
            raise ValueError
        if error is not None and not isinstance(error, str):
            raise ValueError
        thinking = data["thinking"]
        return UnfinishedTurn(
            row["state"], decode_request_data(data, None), data["model_id"],
            deserialize_thinking(json.dumps(thinking)) if thinking is not None else None,
            error, row["created_at"], row["updated_at"],
        )
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise SnowError("session_corrupt", "The unfinished turn could not be read.") from err
