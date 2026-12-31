"""Expanded (``ctrl+o``) tool detail, diff and output-stream rendering.

Pure Rich helpers with no Textual dependency and no filesystem access. Shared
formatting primitives (clipping, tree rows, style lookup) live here and are
reused by :mod:`tool_render` for compact rows and Goal verification blocks.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from ...core.agent_edit import build_diff_display

#: Fixed UTF-8 byte caps for one tool call's displayed arguments / result in
#: the detail block; larger payloads are clipped with a marker.
TOOL_DETAIL_DISPLAY_BYTES = 4096
TOOL_RESULT_DISPLAY_BYTES = 4096

#: Marker appended by :func:`clip_label` when a display text was cut.
TRUNCATED_MARKER = " …[truncated]"

#: Line caps for expanded detail previews so long diffs / logs stay readable.
MAX_DIFF_PREVIEW_LINES = 24
MAX_OUTPUT_PREVIEW_LINES = 16
_OUTPUT_HEAD_LINES = 6
_OUTPUT_TAIL_LINES = 10
MAX_LIST_PREVIEW_ITEMS = 12
MAX_SINGLE_LINE_CHARS = 300

StyleLookup = Callable[[str], Style | None]
RenderedRow = tuple[str | Text, str]


# ---- text, width and unit helpers -------------------------------------------


def clip_utf8(text: str, budget: int) -> str:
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


def clip_label(text: str, limit: int) -> str:
    """Clip ``text`` to ``limit`` bytes, marking the cut for the detail block."""
    clipped = clip_utf8(text, limit)
    if clipped != text:
        return clipped + TRUNCATED_MARKER
    return clipped


def clip_cells(text: str, max_cells: int, *, from_left: bool = False) -> str:
    """Clip ``text`` to ``max_cells`` terminal columns with an ellipsis."""
    if max_cells <= 0:
        return ""
    if cell_len(text) <= max_cells:
        return text
    if max_cells == 1:
        return "…"
    budget = max_cells - 1
    if from_left:
        used = 0
        kept: list[str] = []
        for char in reversed(text):
            wide = max(1, cell_len(char))
            if used + wide > budget:
                break
            kept.append(char)
            used += wide
        return "…" + "".join(reversed(kept))
    used = 0
    out: list[str] = []
    for char in text:
        wide = max(1, cell_len(char))
        if used + wide > budget:
            break
        out.append(char)
        used += wide
    return "".join(out).rstrip() + "…"


def one_line(text: str) -> str:
    """Collapse whitespace / newlines into a single compact line."""
    return " ".join(text.split())


def clip_line_chars(text: str, limit: int = MAX_SINGLE_LINE_CHARS) -> str:
    """Cap one preview body line so minified blobs never flood the terminal."""
    clean = text.replace("\t", "    ").rstrip()
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def format_bytes(size: int) -> str:
    """Compact byte count (``12 B``, ``4.2 KiB``, ``1.3 MiB``)."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    noun = singular if count == 1 else (plural_form or singular + "s")
    return f"{count} {noun}"


def data_dict(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(envelope, dict):
        return None
    data = envelope.get("data")
    return data if isinstance(data, dict) else None


def error_dict(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(envelope, dict):
        return None
    err = envelope.get("error")
    return err if isinstance(err, dict) else None


# ---- styling primitives -----------------------------------------------------


def styled_row(
    parts: list[tuple[str, str | Style | None]],
    *,
    style_for: StyleLookup,
) -> RenderedRow:
    """Assemble one styled ``Text`` row (or plain string when unstyled)."""
    cleaned: list[tuple[str, str | Style | None]] = []
    for text, key in parts:
        if text:
            cleaned.append((text, key))
    while cleaned:
        last_text, last_key = cleaned[-1]
        trimmed = last_text.rstrip()
        if trimmed:
            cleaned[-1] = (trimmed, last_key)
            break
        cleaned.pop()
    if not cleaned:
        return ("", "")
    has_style = any(
        (key if isinstance(key, Style) else style_for(key)) is not None
        for _, key in cleaned
        if key
    )
    if not has_style:
        return ("".join(text for text, _ in cleaned), "")
    row = Text()
    for text, key in cleaned:
        if isinstance(key, Style):
            style: Style | str = key
        elif key:
            resolved = style_for(key)
            style = resolved if resolved is not None else ""
        else:
            style = ""
        row.append(text, style=style)
    return (row, "")


def tree_row(
    branch: str,
    parts: list[tuple[str, str | Style | None]],
    *,
    style_for: StyleLookup,
) -> RenderedRow:
    """One detail row mounted under a tool header with a muted tree connector."""
    return styled_row([(branch, "border"), *parts], style_for=style_for)


def kv_row(
    branch: str,
    label: str,
    value: str,
    *,
    value_key: str = "note",
    style_for: StyleLookup,
) -> RenderedRow:
    return tree_row(
        branch,
        [(f"{label}: ", "detail"), (value, value_key)],
        style_for=style_for,
    )


# ---- diff helpers -----------------------------------------------------------


def resolve_diff(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Diff metadata from ``entry['display']`` or computed from Edit/Write args."""
    display = entry.get("display")
    if isinstance(display, dict) and display.get("kind") == "diff":
        return display
    name = str(entry.get("name", ""))
    args = entry.get("arguments")
    if not isinstance(args, dict):
        return None
    data = data_dict(entry.get("envelope"))
    path = str((data.get("path") if data else None) or args.get("file_path") or "")
    if name == "Edit":
        old_string = args.get("old_string")
        new_string = args.get("new_string")
        if isinstance(old_string, str) and isinstance(new_string, str):
            return build_diff_display(
                path=path,
                change="modified",
                old_text=old_string,
                new_text=new_string,
            )
    elif name == "Write":
        content = args.get("content")
        change = str((data.get("change") if data else None) or "created")
        if isinstance(content, str):
            return build_diff_display(
                path=path,
                change=change,
                old_text=None,
                new_text=content,
            )
    return None


def diff_stat_spans(
    diff: dict[str, Any], *, change: str | None = None
) -> list[tuple[str, str]]:
    """Colored ``+N`` / ``-M`` stat spans for an Edit / Write header."""
    added = int(diff.get("added", 0) or 0)
    removed = int(diff.get("removed", 0) or 0)
    spans: list[tuple[str, str]] = []
    if change:
        spans.append((change, "detail"))
    if added > 0:
        if spans:
            spans.append((" ", "detail"))
        spans.append((f"+{added}", "tool_ok"))
    if removed > 0:
        if spans:
            spans.append((" ", "detail"))
        spans.append((f"-{removed}", "tool_error"))
    return spans


def render_diff_detail(
    diff: dict[str, Any],
    *,
    bytes_size: int | None,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Render a line-numbered red/green diff tree block with graceful truncation."""
    hunks = diff.get("hunks") or []
    change = str(diff.get("change") or "modified")
    omitted_extra = int(diff.get("omitted_lines", 0) or 0)
    footer_parts = [change]
    if bytes_size is not None:
        footer_parts.append(format_bytes(bytes_size))

    if not hunks:
        if change == "created":
            detail = f"created · empty file ({format_bytes(bytes_size or 0)})"
        else:
            detail = " · ".join(["no line changes", *footer_parts])
        return [tree_row("  ╰─ ", [(detail, "detail")], style_for=style_for)]

    flat_count = 0
    max_lineno = 1
    for hunk in hunks:
        for _op, old_no, new_no, _text in hunk.get("lines", ()):
            if flat_count >= MAX_DIFF_PREVIEW_LINES:
                break
            if isinstance(old_no, int) and old_no > max_lineno:
                max_lineno = old_no
            if isinstance(new_no, int) and new_no > max_lineno:
                max_lineno = new_no
            flat_count += 1
        if flat_count >= MAX_DIFF_PREVIEW_LINES:
            break
    num_width = len(str(max_lineno))

    rows: list[RenderedRow] = []
    emitted = 0
    total_lines_in_hunks = sum(len(hunk.get("lines", ())) for hunk in hunks)

    for hunk_idx, hunk in enumerate(hunks):
        if emitted >= MAX_DIFF_PREVIEW_LINES:
            break
        if hunk_idx > 0:
            header = (
                f"··· @@ -{hunk.get('old_start', 1)},{hunk.get('old_count', 0)}"
                f" +{hunk.get('new_start', 1)},{hunk.get('new_count', 0)} @@"
            )
            rows.append(tree_row("  │ ", [(header, "detail")], style_for=style_for))
        for op, old_no, new_no, line_text in hunk.get("lines", ()):
            if emitted >= MAX_DIFF_PREVIEW_LINES:
                break
            lineno = new_no if op == "add" else (old_no if old_no is not None else new_no)
            num_str = f"{lineno:>{num_width}}" if isinstance(lineno, int) else " " * num_width
            body = clip_line_chars(str(line_text))
            if op == "add":
                sign, body_key = "+", "tool_ok"
            elif op == "del":
                sign, body_key = "-", "tool_error"
            else:
                sign, body_key = " ", "note"
            text_part = f" {sign} {body}" if body else f" {sign}"
            rows.append(
                tree_row(
                    "  │ ",
                    [(num_str, "detail"), (text_part, body_key)],
                    style_for=style_for,
                )
            )
            emitted += 1

    omitted = max(0, total_lines_in_hunks - emitted) + omitted_extra
    if omitted > 0:
        rows.append(
            tree_row(
                "  │ ",
                [(f"… {plural(omitted, 'more diff line')} omitted", "warning")],
                style_for=style_for,
            )
        )
    added = int(diff.get("added", 0) or 0)
    removed = int(diff.get("removed", 0) or 0)
    stat_bits: list[tuple[str, str | Style | None]] = [(" · ".join(footer_parts), "detail")]
    if added or removed:
        stat_bits.append((" · ", "detail"))
        if added:
            stat_bits.append((f"+{added}", "tool_ok"))
        if added and removed:
            stat_bits.append((" ", "detail"))
        if removed:
            stat_bits.append((f"-{removed}", "tool_error"))
    rows.append(tree_row("  ╰─ ", stat_bits, style_for=style_for))
    return rows


# ---- folded output preview (Bash & Goal checks) -----------------------------


def _folded_lines(text: str) -> tuple[list[str], int, list[str]]:
    raw = text.rstrip("\n").splitlines()
    if len(raw) <= MAX_OUTPUT_PREVIEW_LINES:
        return raw, 0, []
    head = raw[:_OUTPUT_HEAD_LINES]
    tail = raw[-_OUTPUT_TAIL_LINES:]
    return head, len(raw) - len(head) - len(tail), tail


def render_stream_section(
    label: str,
    text: str,
    *,
    body_key: str,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Render one stdout / stderr section with head+tail folding."""
    clipped = clip_label(text.rstrip("\n"), TOOL_RESULT_DISPLAY_BYTES)
    all_lines = clipped.splitlines()
    if not all_lines:
        return []
    head, omitted, tail = _folded_lines(clipped)
    count_note = f" ({plural(len(all_lines), 'line')})" if len(all_lines) > 1 else ""
    rows: list[RenderedRow] = [
        tree_row("  ├─ ", [(f"{label}{count_note}:", "detail")], style_for=style_for)
    ]
    for line in head:
        clean = clip_line_chars(line)
        rows.append(tree_row("  │  ", [(clean, body_key)] if clean else [], style_for=style_for))
    if omitted > 0:
        rows.append(
            tree_row(
                "  │  ",
                [(f"… {plural(omitted, 'line')} omitted …", "warning")],
                style_for=style_for,
            )
        )
    for line in tail:
        clean = clip_line_chars(line)
        rows.append(tree_row("  │  ", [(clean, body_key)] if clean else [], style_for=style_for))
    return rows


def first_error_excerpt(stdout: str, stderr: str, note: str | None = None) -> str | None:
    """Pick the single most helpful failure line from stderr / stdout / note."""
    err_lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if err_lines:
        for candidate in reversed(err_lines):
            if any(
                m in candidate
                for m in ("Error", "FAILED", "failed", "Exception", "Assertion", "error:")
            ):
                return candidate
        return err_lines[0]
    out_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if out_lines:
        for candidate in reversed(out_lines):
            if any(m in candidate for m in ("FAILED", "Error", "error:", "failed", "Assertion")):
                return candidate
        return out_lines[-1]
    return note.strip() if note and note.strip() else None


# ---- expanded detail builders -----------------------------------------------


def _format_arg_value(value: Any) -> str:
    if isinstance(value, str):
        return one_line(value)
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def render_args_rows(
    entry: dict[str, Any],
    *,
    skip_keys: frozenset[str] = frozenset(),
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Structured key-value lines for arguments, clipped at TOOL_DETAIL_DISPLAY_BYTES."""
    arguments = entry.get("arguments")
    raw_args = entry.get("raw_args")
    if isinstance(arguments, dict):
        items = [(k, v) for k, v in arguments.items() if k not in skip_keys]
        if not items:
            return []
        rows: list[RenderedRow] = []
        used = 0
        for key, value in items:
            raw_val = _format_arg_value(value)
            remaining = TOOL_DETAIL_DISPLAY_BYTES - used
            if remaining <= 0:
                rows.append(
                    tree_row("  │ ", [(TRUNCATED_MARKER.strip(), "warning")], style_for=style_for)
                )
                break
            clipped = clip_label(raw_val, remaining)
            used += len(clipped.encode("utf-8"))
            rows.append(kv_row("  ├─ ", str(key), clipped, style_for=style_for))
        return rows
    if isinstance(raw_args, str) and raw_args:
        clipped = clip_label(raw_args, TOOL_DETAIL_DISPLAY_BYTES)
        return [
            kv_row(
                "  ├─ ",
                "args (invalid JSON)",
                clipped,
                value_key="note",
                style_for=style_for,
            )
        ]
    return []


def _render_bash_detail(
    entry: dict[str, Any],
    *,
    duration_text: str | None,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    args = entry.get("arguments") if isinstance(entry.get("arguments"), dict) else {}
    data = data_dict(entry.get("envelope")) or {}
    rows: list[RenderedRow] = []
    backgrounded = bool(data.get("backgrounded"))
    cmd_id = data.get("command_id")
    if isinstance(cmd_id, str) and cmd_id:
        pid = data.get("pid")
        id_val = f"{cmd_id} (pid {pid})" if isinstance(pid, int) else cmd_id
        rows.append(kv_row("  ├─ ", "id", id_val, value_key="detail", style_for=style_for))
    command = args.get("command")
    if isinstance(command, str) and command.strip():
        clipped_cmd = clip_label(one_line(command), TOOL_DETAIL_DISPLAY_BYTES)
        rows.append(kv_row("  ├─ ", "cmd", clipped_cmd, value_key="", style_for=style_for))
    workdir = args.get("workdir")
    if isinstance(workdir, str) and workdir:
        rows.append(kv_row("  ├─ ", "workdir", workdir, value_key="note", style_for=style_for))
    stdout = str(data.get("stdout") or "")
    stderr = str(data.get("stderr") or "")
    if stdout.strip():
        rows.extend(render_stream_section("stdout", stdout, body_key="note", style_for=style_for))
    if stderr.strip():
        rows.extend(render_stream_section("stderr", stderr, body_key="error", style_for=style_for))
    if not stdout.strip() and not stderr.strip():
        empty_label = "(no output yet)" if backgrounded else "(no output)"
        rows.append(tree_row("  ├─ ", [(empty_label, "detail")], style_for=style_for))
    if data.get("note") and not backgrounded:
        note_text = clip_label(str(data["note"]), TOOL_RESULT_DISPLAY_BYTES)
        rows.append(kv_row("  ├─ ", "note", note_text, value_key="warning", style_for=style_for))
    if backgrounded:
        footer_bits: list[tuple[str, str | Style | None]] = [
            ("running in background", "warning"),
            (" · ", "detail"),
            ("24h limit", "detail"),
            (" · ", "detail"),
            ("/bg to inspect", "detail"),
        ]
        if data.get("truncated"):
            footer_bits.extend([(" · ", "detail"), ("truncated", "warning")])
        rows.append(tree_row("  ╰─ ", footer_bits, style_for=style_for))
        return rows
    exit_code = data.get("exit_code")
    timed_out = bool(data.get("timed_out"))
    footer_bits = []
    if timed_out:
        footer_bits.append(("timed out", "warning"))
        if isinstance(exit_code, int):
            footer_bits.append((f" (exit {exit_code})", "detail"))
    elif isinstance(exit_code, int):
        footer_bits.append((f"exit {exit_code}", "detail"))
    if data.get("truncated"):
        if footer_bits:
            footer_bits.append((" · ", "detail"))
        footer_bits.append(("truncated", "warning"))
    if duration_text:
        if footer_bits:
            footer_bits.append((" · ", "detail"))
        footer_bits.append((duration_text, "detail"))
    if footer_bits:
        rows.append(tree_row("  ╰─ ", footer_bits, style_for=style_for))
    return rows


def _generic_result_summary(envelope: dict[str, Any] | None) -> str:
    if not isinstance(envelope, dict):
        return "(no result reported)"
    if envelope.get("ok") is True:
        data = envelope.get("data")
        if isinstance(data, dict):
            parts = []
            for key, value in list(data.items())[:8]:
                if isinstance(value, list):
                    parts.append(f"{key}={len(value)}")
                elif isinstance(value, dict):
                    parts.append(f"{key}={{...}}")
                else:
                    parts.append(f"{key}={value}")
            if envelope.get("truncated"):
                parts.append("truncated")
            if envelope.get("note"):
                parts.append(f"note: {envelope['note']}")
            return " ".join(parts) or "ok"
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        return clip_utf8(text, 256) or "ok"
    err = error_dict(envelope) or {}
    return f"error[{err.get('code', 'unknown')}]: {err.get('message', '')}"


def _skipped_args(name: str) -> frozenset[str]:
    """Arguments the transcript already printed in full: a submitted plan's body."""
    return frozenset({"plan"}) if name == "SubmitPlan" else frozenset()


def render_tool_detail_rows(
    entry: dict[str, Any],
    *,
    ok: bool,
    error_code: str | None,
    duration_text: str | None,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Build tree-mounted expanded detail rows for one finished tool call.

    A call that did not get what it asked for is a result the model handled,
    so its detail states the failure like any other value: the turn failing
    is what error emphasis is for.
    """
    name = str(entry.get("name", ""))
    args = entry.get("arguments") if isinstance(entry.get("arguments"), dict) else {}
    envelope = entry.get("envelope")
    data = data_dict(envelope)

    if not ok:
        rows = render_args_rows(entry, skip_keys=_skipped_args(name), style_for=style_for)
        err = error_dict(envelope)
        code = error_code or (str(err.get("code")) if err and err.get("code") else "unknown")
        message = str(err.get("message") or "") if err else ""
        err_text = f"error[{code}]: {message}" if message else f"error[{code}]"
        clipped_err = clip_label(err_text, TOOL_RESULT_DISPLAY_BYTES)
        next_steps = err.get("next_steps") if err and isinstance(err.get("next_steps"), list) else []
        branch = "  ├─ " if next_steps else "  ╰─ "
        rows.append(tree_row(branch, [(clipped_err, "note")], style_for=style_for))
        for idx, step in enumerate(next_steps[:3]):
            last = idx == len(next_steps[:3]) - 1
            rows.append(
                kv_row(
                    "  ╰─ " if last else "  ├─ ",
                    "next",
                    clip_line_chars(str(step)),
                    value_key="note",
                    style_for=style_for,
                )
            )
        return rows

    if name in ("Edit", "Write"):
        diff = resolve_diff(entry)
        bytes_size = data.get("bytes") if data and isinstance(data.get("bytes"), int) else None
        if diff is not None:
            return render_diff_detail(diff, bytes_size=bytes_size, style_for=style_for)

    if name == "Bash" and data is not None:
        return _render_bash_detail(entry, duration_text=duration_text, style_for=style_for)

    if name == "Read" and data is not None:
        rows = []
        path = data.get("path") or args.get("file_path")
        if isinstance(path, str) and path:
            rows.append(kv_row("  ├─ ", "path", path, value_key="", style_for=style_for))
        lines = data.get("lines")
        if isinstance(lines, list) and lines:
            shown = lines[:MAX_LIST_PREVIEW_ITEMS]
            max_no = max(
                (item.get("line", 1) for item in shown if isinstance(item, dict)),
                default=1,
            )
            num_w = len(str(max_no))
            for item in shown:
                if not isinstance(item, dict):
                    continue
                lineno = item.get("line", "")
                text = clip_line_chars(str(item.get("text", "")))
                rows.append(
                    tree_row(
                        "  │  ",
                        [(f"{lineno:>{num_w}}", "detail"), (f"  {text}" if text else "", "note")],
                        style_for=style_for,
                    )
                )
            extra = len(lines) - len(shown)
            if extra > 0:
                rows.append(
                    tree_row(
                        "  │  ",
                        [(f"… {plural(extra, 'more line')} omitted", "detail")],
                        style_for=style_for,
                    )
                )
        elif isinstance(data.get("bytes"), int):
            rows.append(
                kv_row("  ├─ ", "bytes", str(data["bytes"]), value_key="note", style_for=style_for)
            )
        footer = [plural(len(lines), "line")] if isinstance(lines, list) else ["ok"]
        if data.get("truncated"):
            footer.append("truncated")
        if data.get("note"):
            footer.append(clip_line_chars(str(data["note"]), 120))
        rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
        return rows

    if name == "Glob" and data is not None:
        rows = []
        if isinstance(args.get("pattern"), str):
            rows.append(
                kv_row("  ├─ ", "pattern", args["pattern"], value_key="", style_for=style_for)
            )
        if isinstance(args.get("path"), str) and args["path"]:
            rows.append(
                kv_row("  ├─ ", "path", args["path"], value_key="note", style_for=style_for)
            )
        if args.get("hidden"):
            rows.append(kv_row("  ├─ ", "hidden", "true", value_key="note", style_for=style_for))
        paths = data.get("paths")
        if isinstance(paths, list):
            for path in paths[:MAX_LIST_PREVIEW_ITEMS]:
                rows.append(tree_row("  │  ", [(str(path), "note")], style_for=style_for))
            extra = len(paths) - MAX_LIST_PREVIEW_ITEMS
            if extra > 0:
                rows.append(
                    tree_row(
                        "  │  ",
                        [(f"… +{plural(extra, 'more file')}", "detail")],
                        style_for=style_for,
                    )
                )
            footer = [plural(len(paths), "file")]
            if data.get("truncated"):
                footer.append("truncated")
            rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
            return rows

    if name == "Grep" and data is not None:
        rows = []
        query = args.get("pattern")
        if isinstance(query, str):
            q_val = f"{query} (literal)" if args.get("literal") else query
            if args.get("ignore_case"):
                q_val += " (ignore case)"
            rows.append(kv_row("  ├─ ", "pattern", q_val, value_key="", style_for=style_for))
        if isinstance(args.get("glob"), str) and args["glob"]:
            rows.append(
                kv_row("  ├─ ", "glob", args["glob"], value_key="note", style_for=style_for)
            )
        if isinstance(args.get("path"), str) and args["path"]:
            rows.append(
                kv_row("  ├─ ", "path", args["path"], value_key="note", style_for=style_for)
            )
        if data.get("files"):
            files = [str(item) for item in data["files"]]
            for path in files[:MAX_LIST_PREVIEW_ITEMS]:
                rows.append(tree_row("  │  ", [(path, "note")], style_for=style_for))
            extra = len(files) - MAX_LIST_PREVIEW_ITEMS
            if extra > 0:
                rows.append(
                    tree_row(
                        "  │  ",
                        [(f"… +{plural(extra, 'more file')}", "detail")],
                        style_for=style_for,
                    )
                )
            footer = [plural(len(files), "file")]
            if data.get("truncated"):
                footer.append("truncated")
            rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
            return rows
        matches = data.get("matches")
        if isinstance(matches, list):
            for item in matches[:MAX_LIST_PREVIEW_ITEMS]:
                if not isinstance(item, dict):
                    continue
                loc = f"{item.get('path', '')}:{item.get('line', '')}"
                body = clip_line_chars(str(item.get("text", "")), 160)
                rows.append(
                    tree_row(
                        "  │  ",
                        [(loc, "detail"), (f"  {body}" if body else "", "note")],
                        style_for=style_for,
                    )
                )
            extra = len(matches) - MAX_LIST_PREVIEW_ITEMS
            if extra > 0:
                rows.append(
                    tree_row(
                        "  │  ",
                        [(f"… +{plural(extra, 'more match', 'more matches')}", "detail")],
                        style_for=style_for,
                    )
                )
            footer = [plural(len(matches), "match", "matches")]
            if data.get("truncated"):
                footer.append("truncated")
            rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
            return rows

    if name == "WebFetch" and data is not None:
        rows = []
        url = data.get("url") or args.get("url")
        if isinstance(url, str):
            rows.append(kv_row("  ├─ ", "url", url, value_key="", style_for=style_for))
        if isinstance(data.get("title"), str) and data["title"].strip():
            rows.append(
                kv_row("  ├─ ", "title", one_line(data["title"]), value_key="note", style_for=style_for)
            )
        if isinstance(data.get("content_type"), str):
            rows.append(
                kv_row("  ├─ ", "type", data["content_type"], value_key="detail", style_for=style_for)
            )
        text = str(data.get("text") or "")
        if text.strip():
            for line in [row for row in text.splitlines() if row.strip()][:6]:
                rows.append(tree_row("  │  ", [(clip_line_chars(line, 160), "note")], style_for=style_for))
        footer = [format_bytes(len(text.encode("utf-8")))]
        if data.get("truncated"):
            footer.append("truncated")
        if data.get("note"):
            footer.append(clip_line_chars(str(data["note"]), 120))
        rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
        return rows

    if name == "WebSearch" and data is not None:
        rows = []
        if isinstance(data.get("query"), str):
            rows.append(kv_row("  ├─ ", "query", data["query"], value_key="", style_for=style_for))
        if isinstance(data.get("provider"), str):
            prov = data["provider"]
            if data.get("fell_back"):
                prov += " (failover)"
            rows.append(kv_row("  ├─ ", "provider", prov, value_key="detail", style_for=style_for))
        results = data.get("results")
        if isinstance(results, list):
            for idx, item in enumerate(results[:MAX_LIST_PREVIEW_ITEMS], 1):
                if not isinstance(item, dict):
                    continue
                title = clip_line_chars(str(item.get("title") or "(untitled)"), 100)
                url = str(item.get("url") or "")
                parts: list[tuple[str, str | Style | None]] = [
                    (f"{idx}. ", "detail"),
                    (title, "note"),
                ]
                if url:
                    parts.append((f"  {clip_line_chars(url, 90)}", "detail"))
                rows.append(tree_row("  │  ", parts, style_for=style_for))
            rows.append(
                tree_row("  ╰─ ", [(plural(len(results), "result"), "detail")], style_for=style_for)
            )
            return rows

    if name == "Subagent" and data is not None:
        rows = []
        role = data.get("role") or args.get("role")
        if isinstance(role, str) and role:
            rows.append(kv_row("  ├─ ", "role", role, value_key="", style_for=style_for))
        title = data.get("title") or args.get("title")
        if isinstance(title, str) and title.strip():
            rows.append(
                kv_row("  ├─ ", "title", one_line(title), value_key="note", style_for=style_for)
            )
        if isinstance(args.get("task"), str) and args["task"].strip():
            rows.append(
                kv_row(
                    "  ├─ ",
                    "task",
                    clip_label(one_line(args["task"]), TOOL_DETAIL_DISPLAY_BYTES),
                    value_key="note",
                    style_for=style_for,
                )
            )
        wt = data.get("worktree")
        if isinstance(wt, dict) and wt.get("isolated"):
            wt_desc = (
                "cleaned (no changes)"
                if wt.get("cleaned")
                else f"{wt.get('branch') or wt.get('name')} ({wt.get('path')})"
            )
            rows.append(kv_row("  ├─ ", "worktree", str(wt_desc), value_key="detail", style_for=style_for))
        reply = data.get("reply")
        if isinstance(reply, str) and reply.strip():
            rows.extend(
                render_stream_section(
                    "reply",
                    clip_label(reply, TOOL_RESULT_DISPLAY_BYTES),
                    body_key="note",
                    style_for=style_for,
                )
            )
        footer = [str(data.get("status") or "ok")]
        if duration_text:
            footer.append(duration_text)
        if isinstance(data.get("run_id"), str) and data["run_id"]:
            footer.append(data["run_id"])
        rows.append(tree_row("  ╰─ ", [(" · ".join(footer), "detail")], style_for=style_for))
        return rows

    rows = render_args_rows(entry, skip_keys=_skipped_args(name), style_for=style_for)
    clipped = clip_label(_generic_result_summary(envelope), TOOL_RESULT_DISPLAY_BYTES)
    rows.append(kv_row("  ╰─ ", "result", clipped, value_key="note", style_for=style_for))
    return rows
