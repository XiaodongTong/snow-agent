"""Size limits for model-facing tool results."""

from __future__ import annotations

import json
from typing import Any

#: Serialized size the workspace tools keep one page of a listing under. The
#: loop bounds one tool result at 64 KiB (:class:`LoopLimits`), and a result
#: above it is replaced by a clipped marker - so a tool that pages its output
#: measures what it returns as serialized, not only the text it holds.
TOOL_RESULT_PAGE_BYTES = 56 * 1024


def serialized_bytes(value: Any) -> int:
    """Size of ``value`` as the loop serializes a tool result, in bytes."""
    return len(_json_text(value).encode("utf-8"))


def _clip_utf8(text: str, budget: int) -> str:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes on a character boundary."""
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8", errors="replace"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out)


def _json_text(value: Any) -> str:
    """Serialize ``value`` for a tool result; never raises."""
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return str(value)


def bounded_tool_result(result: dict[str, Any], limit: int) -> dict[str, Any]:
    """Bound one tool result envelope to ``limit`` serialized bytes.

    Oversized results keep the envelope shape: successful results carry the
    clipped JSON text of ``data`` with ``truncated: true`` plus a ``note``,
    failures keep their error ``code`` with a clipped ``message``. The clip
    budget is tightened iteratively because re-serializing the clipped text
    escapes quotes, so a single estimate can still exceed the limit.
    """
    if limit > 0:
        payload = _json_text(result)
        if len(payload.encode("utf-8")) <= limit:
            return result
    note = f"Tool result truncated at the {limit}-byte limit."
    if result.get("ok") is True:
        envelope: dict[str, Any] = {
            "ok": True,
            "data": "",
            "truncated": True,
            "note": note,
        }
        source = _json_text(result.get("data"))
    else:
        error = result.get("error")
        error = error if isinstance(error, dict) else {}
        envelope = {
            "ok": False,
            "error": {"code": str(error.get("code", "unknown")), "message": ""},
            "truncated": True,
            "note": note,
        }
        source = str(error.get("message", ""))
    budget = max(limit - (len(_json_text(envelope).encode("utf-8")) - 2), 1)
    while True:
        clipped = _clip_utf8(source, budget)
        if result.get("ok") is True:
            envelope["data"] = clipped
        else:
            envelope["error"]["message"] = clipped
        encoded = len(_json_text(envelope).encode("utf-8"))
        if encoded <= limit or budget <= 1:
            return envelope
        budget = max(budget - (encoded - limit), 1)


def bounded_subagent_result(
    role: str,
    run_id: str,
    status: str,
    *,
    reply: str = "",
    error: tuple[str, str] | None = None,
    limit: int,
) -> dict[str, Any]:
    """Clip the text of a child outcome while keeping its correlation metadata."""
    data = {"role": role, "run_id": run_id, "status": status}
    result: dict[str, Any] = {"ok": error is None, "data": data}
    if error is None:
        destination, key, source = data, "reply", reply
    else:
        code, source = error
        destination, key = {"code": code}, "message"
        result["error"] = destination
    destination[key] = source
    if len(_json_text(result).encode("utf-8")) <= limit:
        return result
    result["truncated"] = True
    result["note"] = f"Tool result truncated at the {limit}-byte limit."
    destination[key] = ""
    budget = max(0, limit - len(_json_text(result).encode("utf-8")))
    while budget:
        destination[key] = _clip_utf8(source, budget)
        overflow = len(_json_text(result).encode("utf-8")) - limit
        if overflow <= 0:
            return result
        budget = max(0, budget - overflow)
    destination[key] = ""
    return result
