"""Private, per-attempt diagnostics. Only the indexed history is resumable."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import platform_fs as fs
from .agent_evidence import EvidencePolicy
from .agent_session_codec import message_to_public_dict, validate_session_id
from .agent_tool_results import result_json
from .agent_tool_text import tool_envelope
from .errors import SnowError
from .logutil import log_event
from .model_messages import (
    NeutralMessage,
    StreamDone,
    ToolCallPart,
    ToolResultPart,
    neutral_tool_results,
)


def _redacted_result(content: str) -> dict[str, Any]:
    result: dict[str, Any] = {"redacted": True}
    envelope = tool_envelope(content)
    if envelope and isinstance(envelope["ok"], bool):
        result["ok"] = envelope["ok"]
        error = envelope.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            result["error"] = {"code": error["code"]}
    return result


class TurnJournal:
    """Write complete JSON lines before publishing history or tool events.

    A separate file per attempt keeps a failed attempt intact even when the
    same turn number is subsequently committed. Never append after an I/O
    error: the final line may be torn.
    """

    def __init__(self, base: Path, sid: str, turn_no: int, model: str, policy: EvidencePolicy):
        self.path = base / "sessions" / f"partial-{validate_session_id(sid)}-{uuid4().hex}.jsonl"
        self._sid = sid
        self._policy = replace(policy, word_list=False)
        self._request = 0
        self._calls: dict[str, ToolCallPart] = {}
        self._fd: int | None = None
        self._created = False
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if fs.is_symlink_or_junction(self.path.parent):
                raise OSError("Unexpected session directory symlink")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
            self._fd = os.open(self.path, fs.open_binary_flags(flags), 0o600)
            self._created = True
        except OSError:
            log_event("agent_journal_unavailable", session_id=sid)
            return
        self._write(
            "start",
            session_id=sid,
            turn_no=turn_no,
            model=policy.redact(model),
            incomplete=True,
            v=1,
        )

    def _write(self, event: str, **data: Any) -> None:
        if self._fd is None:
            return
        try:
            row = dict(event=event, time_ns=time.time_ns(), request_no=self._request, **data)
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            buf = memoryview(line.encode("utf-8", errors="backslashreplace"))
            while buf:
                written = os.write(self._fd, buf)
                if not written:
                    raise OSError("Short journal write")
                buf = buf[written:]
            os.fsync(self._fd)
        except (OSError, TypeError, ValueError, RecursionError):
            self._disable()

    def _disable(self) -> None:
        log_event("agent_journal_write_failed", session_id=self._sid)
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                log_event("agent_journal_close_failed", session_id=self._sid)
            self._fd = None
        self._calls.clear()
        self._policy = EvidencePolicy()

    def committed(self) -> None:
        self.close()
        try:
            if self._created and not fs.is_symlink_or_junction(self.path.parent):
                self.path.unlink(missing_ok=True)
        except OSError:
            log_event("agent_journal_cleanup_failed", session_id=self._sid)

    def request(self) -> None:
        self._request += 1
        self._calls.clear()
        self._write("request")

    def response(self, done: StreamDone) -> None:
        self._write(
            "response",
            usage=asdict(done.usage) if done.usage else None,
            stop_reason=done.diagnostics()["stop_reason"],
        )

    def stopped(self, outcome: str) -> None:
        self._write("stop", outcome=outcome)

    def _part(self, part: dict) -> dict:
        if part["type"] != "tool_result":
            if part["type"] == "tool_call" and part.get("arguments") is not None:
                part.pop("raw_args", None)
                if self._policy.private_call(self._calls[part["call_id"]]):
                    part["arguments"] = {"redacted": True}
            return self._policy.redact_data(part)

        call = self._calls.get(part["call_id"])
        result = ToolResultPart(part["call_id"], part["name"], part.pop("content"))
        clean = self._policy.redact_data(part)
        if call is None or self._policy.private_result(call, result):
            content = _redacted_result(result.content)
        else:
            content = json.loads(result.content)
        clean["content"] = result_json(self._policy.redact_data(content))
        return clean

    def message(self, message: NeutralMessage, **extra: Any) -> None:
        if self._fd is None:
            return
        try:
            if message.role == "assistant":
                self._calls = {p.call_id: p for p in message.parts if isinstance(p, ToolCallPart)}
            parts = [
                self._part(part)
                for part in message_to_public_dict(message)["parts"]
                if part["type"] in ("text", "image", "tool_call", "tool_result")
            ]
            self._write("message", role=message.role, parts=parts, **extra)
        except (SnowError, TypeError, ValueError, RecursionError):
            self._disable()

    def tool(self, call: Any, result: dict, index: int, duration_ms: int) -> None:
        (message,) = neutral_tool_results([call], [result])
        self.message(message, call_index=index, duration_ms=duration_ms)
