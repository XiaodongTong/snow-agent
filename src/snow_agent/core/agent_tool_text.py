"""The model-facing text of the built-in agent's tool results.

The six workspace tools (Glob, Grep, Read, Write, Edit, Bash) hand the model
plain text in the shape other agents use - one path per line, ``Found N
matches``, ``<line>: <content>``, ``Exit code: N`` - and WebFetch hands over
the page as the text it was read as, not as a JSON envelope. The structured
result envelope stays what the session stores and the TUI renders. The text
is derived from the stored envelope when a request is encoded, so nothing
persisted changes shape and a resumed session shows the same text.

:func:`tool_result_text` returns the stored content unchanged for any other
tool and for anything that is not an ``ok`` envelope;
:func:`tool_result_failed` tells whether a stored result is a failure, for
protocols that flag one.
"""

from __future__ import annotations

import json
from typing import Any

from .model_messages import ToolResultPart

#: Largest model-facing tool result; beyond it the text is cut at a line end.
MAX_TOOL_TEXT_BYTES = 64 * 1024

_TRUNCATED = (
    "(Results are truncated: showing first {count} results.)"
)


def tool_envelope(content: str) -> dict[str, Any] | None:
    """The ``ok`` envelope stored as a tool result, if ``content`` is one."""
    if not isinstance(content, str) or not content.startswith("{"):
        return None
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and "ok" in value else None


def tool_result_failed(content: str) -> bool:
    """Whether a stored tool result is a failure envelope."""
    envelope = tool_envelope(content)
    return envelope is not None and envelope.get("ok") is not True


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number} {singular if number == 1 else plural or singular + 's'}"


def search_continuation(data: dict[str, Any]) -> str:
    """Keep the result file and its Read cursor together in request text."""
    saved = data.get("saved_path")
    following = data.get("next")
    if isinstance(saved, str) and type(following) is int:
        return f"Search results saved to {saved}. Continue with Read at offset: {following}."
    return ""


def _search_text(lines: list[str], data: dict[str, Any], count: int) -> str:
    status = []
    note = data.get("note")
    complete = data.get("search_complete")
    if complete is False:
        status.append("Search incomplete.")
    elif complete is None and data.get("truncated") and note:
        status.append("Search may be incomplete.")
    if note:
        status.append(str(note))
    total = data.get("total_results")
    if type(total) is int and total > count:
        status.append(f"Showing {count} of {total} results found.")
    elif complete is None and data.get("truncated") and not note and count:
        return "\n".join([*lines, "", _TRUNCATED.format(count=count)])
    elif complete is None and data.get("truncated") and not note:
        status.append("Search may be incomplete.")
    if continuation := search_continuation(data):
        status.append(continuation)
    if not status:
        return "\n".join(lines)
    # Keep completion and continuation visible even for a long inline page.
    return "\n".join([" ".join(status), *lines])


def _glob(data: dict[str, Any]) -> str:
    paths = [str(path) for path in data.get("paths") or []]
    if not paths and not data.get("truncated"):
        note = data.get("note")
        return f"No files found ({str(note).rstrip('.')})" if note else "No files found"
    return _search_text(paths, data, len(paths))


def _grep(data: dict[str, Any]) -> str:
    files = [str(path) for path in data.get("files") or []]
    matches = [item for item in data.get("matches") or [] if isinstance(item, dict)]
    if files:
        lines = [f"Found {_count(len(files), 'file')}"] + files
    elif matches:
        lines = [f"Found {_count(len(matches), 'match', 'matches')}"]
        current: Any = object()
        for item in matches:
            if item.get("path") != current:
                current = item.get("path")
                lines.append(f"{current}:")
            lines.append(f"  Line {item.get('line')}: {item.get('text', '')}")
    elif data.get("truncated"):
        lines = ["No matches in the searched portion."] if not data.get("total_results") else []
    else:
        lines = ["No matches found"]
    return _search_text(lines, data, len(files or matches))


def _read(data: dict[str, Any]) -> str:
    path = data.get("path", "")
    if data.get("media_type") in ("image/png", "image/jpeg") and "lines" not in data:
        meta: list[str] = []
        width = data.get("width")
        height = data.get("height")
        if type(width) is int and type(height) is int:
            meta.append(f"{width}x{height}")
        meta.append(data["media_type"])
        size = data.get("bytes")
        if type(size) is int:
            meta.append(f"{size} bytes")
        text = f"Read image {path} ({', '.join(meta)})"
        label = data.get("image")
        if isinstance(label, str) and label:
            text += f" {label}"
        note = data.get("note")
        if note:
            text += f"\n({str(note).rstrip('.')})"
        return text
    lines = [item for item in data.get("lines") or [] if isinstance(item, dict)]
    if not lines:
        text = f"Read file {path}, 0 lines"
    else:
        text = f"Read file {path}, lines {data.get('start_line', 1)}-{lines[-1].get('line')}"
        total = data.get("total_lines")
        if isinstance(total, int):
            text += f" of {total}"
        text += "\n" + "\n".join(f"{item.get('line')}: {item.get('text', '')}" for item in lines)
    following = data.get("next")
    note = data.get("note")
    if isinstance(following, int):
        # The marker says all a continuing file has to say, except when a
        # single line was cut.
        text += f"\n[Output truncated. Continue reading with offset: {following}]"
        if note and str(note).startswith("A line longer than a page"):
            text += f"\n({str(note).rstrip('.')})"
    elif note:
        text += f"\n({str(note).rstrip('.')})"
    return text


def _write(data: dict[str, Any]) -> str:
    text = (
        f"{'Created' if data.get('change') == 'created' else 'Wrote'} file {data.get('path', '')}"
    )
    if data.get("parent_created"):
        text += " (its directory was created too)"
    return text


def _edit(data: dict[str, Any]) -> str:
    replacements = data.get("replacements")
    count = f" ({_count(replacements, 'replacement')})" if isinstance(replacements, int) else ""
    return f"Edited {data.get('path', '')}{count}"


def _streams(data: dict[str, Any]) -> str:
    """stdout, then stderr behind a marker when there is any."""
    out = str(data.get("stdout") or "")
    err = str(data.get("stderr") or "")
    if not err:
        return out
    if out and not out.endswith("\n"):
        out += "\n"
    return f"{out}[stderr]\n{err}"


def _bash(data: dict[str, Any]) -> str:
    body = _streams(data)
    if data.get("backgrounded"):
        head = (
            f"Command moved to the background (command ID:"
            f" {data.get('command_id')}). It keeps running and you will be"
            " notified with its final result."
        )
        text = f"{head}\n{body}" if body else head
    else:
        exit_code = data.get("exit_code")
        text = body or "(no output)"
        if isinstance(exit_code, int) and exit_code != 0:
            why = f" (killed by signal {-exit_code})" if exit_code < 0 else ""
            if text and not text.endswith("\n"):
                text += "\n"
            text += f"Exit code: {exit_code}{why}"
        if data.get("timed_out"):
            text += "\nCommand timed out and was terminated."
    # A finished shell can leave children behind even on exit code zero.
    # Keep its diagnostics. Hand-off and timeout already have their own text.
    notes = []
    for sentence in str(data.get("note") or "").split(". "):
        if not sentence or sentence.startswith("A negative exit_code"):
            continue
        if data.get("backgrounded") or data.get("timed_out"):
            if "skipped" not in sentence and "clipped" not in sentence:
                continue
        notes.append(f"({sentence.strip().rstrip('.')})")
    return "\n".join([text, *notes])


def _webfetch(data: dict[str, Any]) -> str:
    """The page as it was read, behind the URL it came from and its title.

    A page that was cut is followed by the file it was saved to and the line
    Read continues at; notes come last in parentheses.
    """
    head = f"Fetched {data.get('url', '')}"
    title = data.get("title")
    if isinstance(title, str) and title.strip():
        head += f" (title: {' '.join(title.split())})"  # a title written across lines
    text = str(data.get("text") or "")
    note = data.get("note")
    if not text:
        # An empty body says so instead of ending at the head.
        text = f"({str(note).rstrip('.')})" if note else "(no content)"
    else:
        gap = "" if text.endswith("\n") else "\n"
        saved = data.get("saved_path")
        if isinstance(saved, str) and saved:
            marker = f'[Output truncated. The full content was saved to: "{saved}"'
            following = data.get("next")
            if isinstance(following, int):
                marker += f". Continue reading with the Read tool at offset: {following}"
            text += f"{gap}{marker}]"
            gap = "\n"
        if note:
            text += f"{gap}({str(note).rstrip('.')})"
    return f"{head}\n{text}"


_RENDERERS = {
    "Glob": _glob,
    "Grep": _grep,
    "Read": _read,
    "Write": _write,
    "Edit": _edit,
    "Bash": _bash,
    "WebFetch": _webfetch,
}

#: The tools whose ``ok`` envelope becomes plain text for the model.
TEXT_TOOLS = frozenset(_RENDERERS)


def bound_tool_text(text: str, limit: int = MAX_TOOL_TEXT_BYTES) -> str:
    """``text`` cut at a line end to fit ``limit`` bytes, with a marker."""
    if len(text.encode("utf-8")) <= limit:
        return text
    marker = "\n[Output truncated]"
    cut = text.encode("utf-8")[: limit - len(marker.encode("utf-8"))].decode(
        "utf-8", errors="ignore"
    )
    newline = cut.rfind("\n")
    return (cut[:newline] if newline > 0 else cut) + marker


def tool_result_text(name: str, content: str) -> str:
    """The text the model receives for the stored tool result ``content``.

    A rendered tool's envelope becomes plain text; a failure is its message;
    a result that was clipped before it was stored is shown as it is. The
    envelope's ``note`` (what the argument normalisation changed, which keys
    stayed unknown) is repeated on the last line.
    """
    envelope = tool_envelope(content)
    if envelope is None or name not in TEXT_TOOLS:
        return content
    if envelope.get("ok") is not True:
        error = envelope.get("error")
        text = (
            str(error.get("message") or "The tool failed.")
            if isinstance(error, dict)
            else "The tool failed."
        )
    else:
        data = envelope.get("data")
        if isinstance(data, dict):
            text = _RENDERERS[name](data)
        else:
            text = str(data or "")  # a result that was clipped before it was stored
    note = envelope.get("note")
    if note:
        text += ("\n" if text else "") + f"({note})"
    return bound_tool_text(text)


def request_tool_text(part: ToolResultPart) -> str:
    if part.request_text is not None:
        return part.request_text
    return tool_result_text(part.name, part.content)


__all__ = [
    "MAX_TOOL_TEXT_BYTES",
    "TEXT_TOOLS",
    "bound_tool_text",
    "tool_result_failed",
    "tool_result_text",
]
