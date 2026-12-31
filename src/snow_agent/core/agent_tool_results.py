"""Size limits for model-facing tool results."""

from __future__ import annotations

import json
from typing import Any

#: Largest text the model receives for one page of a listing tool (Glob,
#: Grep, Read). The page is measured as that text, never as the envelope it
#: is stored in: the envelope repeats structure on every line, which the
#: model never sees, and counts non-ASCII as its UTF-8 size
#: (:func:`result_json`).
TOOL_RESULT_PAGE_BYTES = 56 * 1024

#: Tools that keep each page of what they return within
#: ``TOOL_RESULT_PAGE_BYTES`` as the model receives it (WebFetch within its
#: own, smaller text budget). Their envelope is larger than that text by its
#: own structure or by JSON escaping, so the loop's bound on a serialized
#: envelope does not apply to them.
PAGED_TOOLS = frozenset({"Glob", "Grep", "Read", "WebFetch", "HistorySearch", "HistoryRead"})


def serialized_bytes(value: Any) -> int:
    """Size of ``value`` as the loop serializes a tool result, in bytes."""
    return len(result_json(value).encode("utf-8"))


def result_json(value: Any) -> str:
    """The JSON text of a tool result, as it is stored, measured and clipped; never raises.

    Non-ASCII characters stay as they are, the way the model receives the
    text of a workspace tool. A CJK character then counts its three UTF-8
    bytes against every size limit instead of the six of a ``\\uXXXX``
    escape, and the result of a tool outside the workspace six no longer
    reaches the model as escape sequences. A value holding lone surrogates
    is not UTF-8 text and keeps the escaped form.
    """
    try:
        text = json.dumps(value, ensure_ascii=False)
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return text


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


def bounded_tool_result(
    result: dict[str, Any], limit: int, *, tool: str | None = None
) -> dict[str, Any]:
    """Bound one tool result envelope to ``limit`` serialized bytes.

    Oversized results keep the envelope shape: successful results carry the
    clipped JSON text of ``data`` with ``truncated: true`` plus a ``note``,
    failures keep their error ``code`` with a clipped ``message``. The clip
    budget is tightened iteratively because re-serializing the clipped text
    escapes quotes, so a single estimate can still exceed the limit. A result
    of a tool in :data:`PAGED_TOOLS` is returned as it is: the tool already
    kept the text the model receives within a page.
    """
    if tool in PAGED_TOOLS:
        return result
    if limit > 0:
        payload = result_json(result)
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
        source = result_json(result.get("data"))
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
    budget = max(limit - (len(result_json(envelope).encode("utf-8")) - 2), 1)
    while True:
        clipped = _clip_utf8(source, budget)
        if result.get("ok") is True:
            envelope["data"] = clipped
        else:
            envelope["error"]["message"] = clipped
        encoded = len(result_json(envelope).encode("utf-8"))
        if encoded <= limit or budget <= 1:
            return envelope
        budget = max(budget - (encoded - limit), 1)


def bounded_subagent_result(
    role: str,
    run_id: str,
    status: str,
    *,
    display_id: str = "",
    title: str = "",
    duration_ms: int | None = None,
    reply: str = "",
    error: tuple[str, str] | None = None,
    worktree: dict[str, Any] | None = None,
    limit: int,
) -> dict[str, Any]:
    """Clip the text of a child outcome while keeping its correlation metadata."""
    data: dict[str, Any] = {"role": role, "run_id": run_id, "status": status}
    if display_id:
        data["display_id"] = display_id
    if title:
        data["title"] = _clip_utf8(title, 96)
    if duration_ms is not None:
        data["duration_ms"] = max(0, int(duration_ms))
    if worktree is not None:
        data["worktree"] = dict(worktree)
    result: dict[str, Any] = {"ok": error is None, "data": data}
    if error is None:
        destination, key, source = data, "reply", reply
    else:
        code, source = error
        destination, key = {"code": code}, "message"
        result["error"] = destination
    destination[key] = source
    if len(result_json(result).encode("utf-8")) <= limit:
        return result
    result["truncated"] = True
    result["note"] = f"Tool result truncated at the {limit}-byte limit."
    destination[key] = ""
    if "title" in data and len(result_json(result).encode("utf-8")) >= limit:
        data.pop("title", None)
    budget = max(0, limit - len(result_json(result).encode("utf-8")))
    while budget:
        destination[key] = _clip_utf8(source, budget)
        overflow = len(result_json(result).encode("utf-8")) - limit
        if overflow <= 0:
            return result
        budget = max(0, budget - overflow)
    destination[key] = ""
    return result
