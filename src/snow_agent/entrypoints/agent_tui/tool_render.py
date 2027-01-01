"""Compact tool-call and Goal verification rendering for the inline TUI.

Pure Rich presentation helpers with no Textual dependency and no filesystem
access: renders running, finished and cancelled tool rows plus Goal check and
review rows in a restrained, unified hierarchy. Expanded (``ctrl+o``) tree
details and Diff / stream previews live in :mod:`tool_detail`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from rich.cells import cell_len
from rich.style import Style

from ...core.agent_background import (
    BackgroundCommandInfo,
    BackgroundNotification,
    derive_subagent_title,
)
from ...core.agent_goal import CheckOutcome, ReviewVerdict
from ...core.agent_plan import PLAN_TOOL, QUESTION_TOOL
from .tool_detail import (
    TOOL_DETAIL_DISPLAY_BYTES,
    TOOL_RESULT_DISPLAY_BYTES,
    RenderedRow,
    StyleLookup,
    clip_cells,
    clip_label,
    clip_utf8,
    data_dict,
    diff_stat_spans,
    error_dict,
    first_error_excerpt,
    format_bytes,
    kv_row,
    one_line,
    plural,
    render_args_rows,
    render_stream_section,
    render_tool_detail_rows,
    resolve_diff,
    styled_row,
    tree_row,
)

#: Minimum wall-clock duration (ms) before a normal tool row prints its timing.
DURATION_DISPLAY_MIN_MS = 100

# The live page (activity group or standalone row) replaces this single cell
# on each animation frame.
TOOL_RUNNING_MARK = "◌"

# A finished call whose result is not a plain success (non-zero exit or a
# failure envelope). Filled: a hollow circle reads as a call still waiting.
TOOL_NEGATIVE_MARK = "●"

# A call that handed its work to the background (a command still running, a
# subagent just started). The live group turns this cell while the run goes on.
TOOL_HANDOFF_MARK = "⟳"


def format_duration(duration_ms: int | None, *, always: bool = False) -> str | None:
    """Compact human duration (``240ms``, ``1.2s``, ``1m 5s``, ``2h 3m``) or ``None``."""
    if duration_ms is None or duration_ms < 0:
        return None
    if not always and duration_ms < DURATION_DISPLAY_MIN_MS:
        return None
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    seconds = duration_ms / 1000.0
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m" if secs == 0 else f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s"


def _name_style(style_for: StyleLookup) -> Style | None:
    base = style_for("tool")
    return base + Style(bold=True) if base is not None else None


def is_tool_interrupted(name: str, ok: bool, envelope: dict[str, Any] | None) -> bool:
    """Whether a finished tool call was cut short and has no result to read.

    Only a command killed at its time limit and a call stopped by the user
    count: both were terminated before they could report anything. A
    backgrounded Bash call is still running, never interrupted.
    """
    if name == "Subagent":
        data = data_dict(envelope)
        if data and data.get("status") == "cancelled":
            return True
        err = error_dict(envelope)
        return bool(err and err.get("code") in ("cancelled", "turn_cancelled"))
    if ok:
        data = data_dict(envelope)
        return bool(data and not data.get("backgrounded") and data.get("timed_out"))
    err = error_dict(envelope)
    return bool(err and err.get("code") == "cancelled")


def has_negative_outcome(name: str, ok: bool, envelope: dict[str, Any] | None) -> bool:
    """Whether a finished tool call states a non-zero exit or a failure envelope.

    Such an outcome is a result the model received and worked with - a
    missing path, rejected arguments, a command that exited non-zero - so
    the row states it like any other outcome instead of flagging it.
    """
    if is_tool_interrupted(name, ok, envelope):
        return False
    if not ok:
        return True
    data = data_dict(envelope)
    if name != "Bash" or not data or data.get("backgrounded"):
        return False
    exit_code = data.get("exit_code")
    return isinstance(exit_code, int) and exit_code != 0


# ---- target extraction and compact summaries --------------------------------


def _read_range_label(path: str, args: dict[str, Any], data: dict[str, Any] | None) -> str:
    start = args.get("offset")
    count = args.get("limit")
    if data and isinstance(data.get("lines"), list) and data["lines"]:
        first_item, last_item = data["lines"][0], data["lines"][-1]
        first_no = first_item.get("line") if isinstance(first_item, dict) else None
        last_no = last_item.get("line") if isinstance(last_item, dict) else None
        if isinstance(first_no, int) and isinstance(last_no, int):
            if first_no > 1 or count is not None:
                return f"{path}:{first_no}-{last_no}"
            return path
    if isinstance(start, int) and isinstance(count, int):
        return f"{path}:{start}-{start + count - 1}"
    if isinstance(start, int) and start > 1:
        return f"{path}:{start}+"
    return path


def _tool_target(
    name: str,
    arguments: dict[str, Any] | None,
    envelope: dict[str, Any] | None,
    *,
    max_cells: int,
) -> str:
    args = arguments if isinstance(arguments, dict) else {}
    data = data_dict(envelope)
    if name == "Read":
        path = (data.get("path") if data else None) or args.get("file_path")
        if isinstance(path, str) and path:
            return clip_cells(_read_range_label(path, args, data), max_cells, from_left=True)
        return ""
    if name in ("Edit", "Write"):
        path = (data.get("path") if data else None) or args.get("file_path")
        if isinstance(path, str) and path:
            return clip_cells(path, max_cells, from_left=True)
        return ""
    if name == "Glob":
        pattern = args.get("pattern")
        path = args.get("path")
        if isinstance(pattern, str) and pattern:
            # a search scoped to ``path`` must not read as a workspace-wide one
            text = pattern
            if isinstance(path, str) and path:
                text = f"{pattern} in {path}"
            return clip_cells(text, max_cells)
        return ""
    if name == "Grep":
        query = args.get("pattern")
        pattern = args.get("glob")
        path = args.get("path")
        if isinstance(query, str) and query:
            # A regex reads with its delimiters; literal text in quotes.
            q_label = f'"{query}"' if args.get("literal") else f"/{query}/"
            text = q_label
            if isinstance(pattern, str) and pattern:
                text = f"{q_label} in {pattern}"
            if isinstance(path, str) and path:
                text = f"{text} under {path}"
            return clip_cells(text, max_cells)
        return ""
    if name == "Bash":
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            return clip_cells(one_line(command), max_cells)
        return ""
    if name == "WebFetch":
        url = (data.get("url") if data else None) or args.get("url")
        return clip_cells(url, max_cells) if isinstance(url, str) and url else ""
    if name == "WebSearch":
        query = (data.get("query") if data else None) or args.get("query")
        return clip_cells(f'"{one_line(query)}"', max_cells) if isinstance(query, str) and query else ""
    if name == "Subagent":
        role = (data or {}).get("role") or args.get("role")
        raw_title = (data or {}).get("title") or args.get("title")
        title = derive_subagent_title(
            raw_title if isinstance(raw_title, str) else None,
            args.get("task") if isinstance(args.get("task"), str) else None,
        )
        bits = [
            one_line(part)
            for part in (role, title)
            if isinstance(part, str) and part.strip()
        ]
        return clip_cells(" · ".join(bits), max_cells) if bits else ""
    if name == QUESTION_TOOL:
        questions = args.get("questions")
        headers = [
            str(item["header"])
            for item in (questions if isinstance(questions, list) else [])
            if isinstance(item, dict) and item.get("header")
        ]
        return clip_cells(" · ".join(headers), max_cells) if headers else ""
    if name == PLAN_TOOL:
        path = args.get("suggested_path")
        return clip_cells(path, max_cells, from_left=True) if isinstance(path, str) and path else ""
    for key in ("path", "file", "command", "query", "url", "name", "pattern"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return clip_cells(one_line(value), max_cells)
    for value in args.values():
        if isinstance(value, str) and value.strip():
            return clip_cells(one_line(value), max_cells)
    return ""


def _compact_summary_spans(
    entry: dict[str, Any],
    *,
    ok: bool,
    error_code: str | None,
) -> list[tuple[str, str]]:
    name = str(entry.get("name", ""))
    envelope = entry.get("envelope")
    data = data_dict(envelope)

    if not ok:
        code = error_code
        if not code:
            err = error_dict(envelope)
            code = str(err.get("code")) if err and err.get("code") else "unknown"
        if name == "Subagent":
            if (data and data.get("status") == "cancelled") or code in (
                "cancelled",
                "turn_cancelled",
            ):
                return [("cancelled", "warning")]
            if data and data.get("status") == "failed":
                return [("failed", "detail")]
        if code == "cancelled":
            return [("cancelled", "warning")]
        return [(code, "detail")]

    if data is None:
        return [("ok", "tool_ok")]

    if name == "Read":
        lines = data.get("lines")
        if isinstance(lines, list):
            parts = [plural(len(lines), "line")]
            if data.get("truncated"):
                parts.append("truncated")
            return [(" · ".join(parts), "detail")]
        if isinstance(data.get("bytes"), int):
            return [(format_bytes(data["bytes"]), "detail")]
        return [("ok", "tool_ok")]

    if name == "Glob":
        paths = data.get("paths")
        if isinstance(paths, list):
            parts = [plural(len(paths), "file")]
            if data.get("truncated"):
                parts.append("truncated")
            return [(" · ".join(parts), "detail")]
        return [("ok", "tool_ok")]

    if name == "Grep":
        matches = data.get("matches")
        if isinstance(matches, list):
            files = data.get("files")
            if isinstance(files, list) and files and not matches:
                summary = plural(len(files), "file")  # the files-only output mode
            else:
                file_count = len(
                    {
                        item.get("path")
                        for item in matches
                        if isinstance(item, dict) and item.get("path")
                    }
                )
                summary = (
                    f"{plural(len(matches), 'match', 'matches')} in {plural(file_count, 'file')}"
                    if matches and file_count
                    else plural(len(matches), "match", "matches")
                )
            if data.get("truncated"):
                summary += " · truncated"
            return [(summary, "detail")]
        return [("ok", "tool_ok")]

    if name == "Edit":
        diff = resolve_diff(entry)
        if diff is not None and (diff.get("added") or diff.get("removed")):
            return diff_stat_spans(diff)
        change = str(data.get("change") or "modified")
        if isinstance(data.get("bytes"), int):
            return [(f"{change} · {format_bytes(data['bytes'])}", "detail")]
        return [(change, "detail")]

    if name == "Write":
        change = str(data.get("change") or "created")
        diff = resolve_diff(entry)
        if diff is not None and (diff.get("added") or diff.get("removed")):
            return diff_stat_spans(diff, change=change)
        if isinstance(data.get("bytes"), int):
            return [(f"{change} · {format_bytes(data['bytes'])}", "detail")]
        return [(change, "detail")]

    if name == "Bash":
        if data.get("backgrounded"):
            cmd_id = data.get("command_id")
            label = f"backgrounded [{cmd_id}]" if isinstance(cmd_id, str) and cmd_id else "backgrounded"
            spans = [(label, "warning")]
            if data.get("truncated"):
                spans.extend([(" · ", "detail"), ("truncated", "warning")])
            return spans
        timed_out = bool(data.get("timed_out"))
        exit_code = data.get("exit_code")
        spans = []
        if timed_out:
            spans.append(("timed out", "warning"))
        elif isinstance(exit_code, int):
            spans.append((f"exit {exit_code}", "detail"))
        else:
            spans.append(("ok", "tool_ok"))
        if data.get("truncated"):
            spans.extend([(" · ", "detail"), ("truncated", "warning")])
        return spans

    if name == "WebFetch":
        bits: list[str] = []
        title = data.get("title")
        if isinstance(title, str) and title.strip():
            bits.append(clip_cells(one_line(title), 32))
        text = data.get("text")
        if isinstance(text, str):
            bits.append(format_bytes(len(text.encode("utf-8"))))
        if data.get("truncated"):
            bits.append("truncated")
        return [(" · ".join(bits), "detail")] if bits else [("ok", "tool_ok")]

    if name == "WebSearch":
        results = data.get("results")
        provider = data.get("provider")
        bits = []
        if isinstance(results, list):
            bits.append(plural(len(results), "result"))
        if isinstance(provider, str) and provider:
            tag = f"{provider}, failover" if data.get("fell_back") else provider
            bits.append(f"({tag})")
        return [(" ".join(bits), "detail")] if bits else [("ok", "tool_ok")]

    if name == "Subagent":
        status = str(data.get("status", "ok"))
        if status == "started":
            return [("started", "warning")]
        return [(status, "detail")]

    if name == QUESTION_TOOL:
        return [("cancelled", "warning")] if data.get("cancelled") else [("answered", "tool_ok")]

    if name == PLAN_TOOL:
        return [(str(data.get("decision") or "ok"), "detail")]

    return [("ok", "tool_ok")]


def _compact_outcome_reason(entry: dict[str, Any], *, ok: bool, width: int) -> str | None:
    name = str(entry.get("name", ""))
    envelope = entry.get("envelope")
    avail = max(20, width - 4)
    if not ok:
        err = error_dict(envelope)
        if err:
            message = str(err.get("message") or "").strip()
            if message:
                return clip_cells(one_line(message), avail)
        return None
    if name == "Bash":
        data = data_dict(envelope)
        if not data:
            return None
        exit_code = data.get("exit_code")
        if data.get("timed_out") or (isinstance(exit_code, int) and exit_code != 0):
            excerpt = first_error_excerpt(
                str(data.get("stdout") or ""),
                str(data.get("stderr") or ""),
                str(data.get("note") or ""),
            )
            return clip_cells(one_line(excerpt), avail) if excerpt else None
    return None


def _target_budget(width: int, fixed_cells: int) -> int:
    return max(16, min(76, max(1, width) - fixed_cells))


# ---- public tool row renderers ----------------------------------------------


def render_tool_running(
    entry: dict[str, Any],
    *,
    width: int,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render an in-progress tool call in compact and expanded shapes."""
    name = str(entry.get("name", ""))
    fixed = cell_len(f"{TOOL_RUNNING_MARK} {name}  …")
    target = _tool_target(
        name, entry.get("arguments"), None, max_cells=_target_budget(width, fixed)
    )
    parts: list[tuple[str, str | Style | None]] = [
        (f"{TOOL_RUNNING_MARK} ", "tool_running"),
        (name, _name_style(style_for) or "tool"),
    ]
    if target:
        parts.extend([(" ", ""), (target, "")])
    parts.append((" …", "detail"))
    head = styled_row(parts, style_for=style_for)
    detail = render_args_rows(
        entry, skip_keys=frozenset({"content", "old_string", "new_string"}), style_for=style_for
    )
    detail.append(tree_row("  ╰─ ", [("running…", "tool_running")], style_for=style_for))
    return [head], [head, *detail]


def _bash_partial_excerpt(envelope: dict[str, Any] | None, *, width: int) -> str | None:
    """Compact preview line of output captured so far when Bash hands off."""
    data = data_dict(envelope)
    if not data:
        return None
    for stream in (str(data.get("stdout") or ""), str(data.get("stderr") or "")):
        lines = [line.strip() for line in stream.splitlines() if line.strip()]
        if lines:
            return clip_cells(one_line(lines[-1]), max(20, width - 5))
    return None


def render_tool_finished(
    entry: dict[str, Any],
    *,
    ok: bool,
    error_code: str | None,
    duration_ms: int | None,
    width: int,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render a finished tool call in compact and expanded (``ctrl+o``) shapes.

    A tool row states how the call ended and never carries error emphasis:
    that belongs to the turn failing, not to a result the model asked for
    and handled. A non-zero exit or a failure envelope is a neutral filled
    ``●`` (:data:`TOOL_NEGATIVE_MARK`); only a call that was cut short (timed
    out, stopped) is pointed out, in the same terms as a cancelled one.
    """
    name = str(entry.get("name", ""))
    envelope = entry.get("envelope")
    data = data_dict(envelope)
    subagent_started = bool(ok and name == "Subagent" and data and data.get("status") == "started")
    backgrounded = bool(
        (ok and name == "Bash" and data and data.get("backgrounded")) or subagent_started
    )
    interrupted = is_tool_interrupted(name, ok, envelope)
    negative = has_negative_outcome(name, ok, envelope)
    summary_spans = _compact_summary_spans(entry, ok=ok, error_code=error_code)
    effective_duration_ms = duration_ms
    if name == "Subagent":
        if subagent_started:
            effective_duration_ms = None
        elif effective_duration_ms is None and data and isinstance(data.get("duration_ms"), int):
            effective_duration_ms = data["duration_ms"]
        duration_text = (
            format_duration(effective_duration_ms, always=True)
            if effective_duration_ms is not None
            else None
        )
    else:
        duration_text = format_duration(effective_duration_ms)

    display_name = name
    if name == "Subagent" and data and isinstance(data.get("display_id"), str) and data["display_id"]:
        display_name = f"Subagent [{data['display_id']}]"

    summary_plain = "".join(text for text, _ in summary_spans)
    tail_plain = f" · {summary_plain}" + (f" · {duration_text}" if duration_text else "")
    fixed = cell_len(f"✓ {display_name} ") + cell_len(tail_plain)
    target = _tool_target(
        name, entry.get("arguments"), envelope, max_cells=_target_budget(width, fixed)
    )

    if backgrounded:
        icon, icon_key = f"{TOOL_HANDOFF_MARK} ", "warning"
    elif interrupted:
        icon, icon_key = "⊘ ", "warning"
    elif negative:
        icon, icon_key = f"{TOOL_NEGATIVE_MARK} ", "tool"
    else:
        icon, icon_key = "✓ ", "tool_ok"
    parts: list[tuple[str, str | Style | None]] = [
        (icon, icon_key),
        (display_name, _name_style(style_for) or "tool"),
    ]
    if target:
        parts.extend([(" ", ""), (target, "")])
    if summary_spans:
        parts.append((" · ", "detail"))
        parts.extend(summary_spans)
    if duration_text:
        parts.extend([(" · ", "detail"), (duration_text, "detail")])
    head = styled_row(parts, style_for=style_for)

    compact_rows: list[RenderedRow] = [head]
    if backgrounded:
        partial = _bash_partial_excerpt(envelope, width=width)
        if partial:
            compact_rows.append(tree_row("  ╰─ ", [(partial, "detail")], style_for=style_for))
    elif interrupted or negative:
        reason = _compact_outcome_reason(entry, ok=ok, width=width)
        if reason:
            key = "warning" if interrupted else "detail"
            compact_rows.append(tree_row("  ╰─ ", [(reason, key)], style_for=style_for))

    detail_rows = render_tool_detail_rows(
        entry,
        ok=ok,
        error_code=error_code,
        duration_text=duration_text,
        style_for=style_for,
    )
    return compact_rows, [head, *detail_rows]


def render_tool_cancelled(
    entry: dict[str, Any],
    *,
    width: int,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Render an interrupted / cancelled tool call."""
    name = str(entry.get("name", ""))
    fixed = cell_len(f"⊘ {name}  · cancelled")
    target = _tool_target(
        name, entry.get("arguments"), None, max_cells=_target_budget(width, fixed)
    )
    parts: list[tuple[str, str | Style | None]] = [
        ("⊘ ", "warning"),
        (name, _name_style(style_for) or "tool"),
    ]
    if target:
        parts.extend([(" ", ""), (target, "")])
    parts.extend([(" · ", "detail"), ("cancelled", "warning")])
    return [styled_row(parts, style_for=style_for)]


def is_background_interrupted(notification: BackgroundNotification) -> bool:
    """Whether a finished background command was killed at its time limit.

    A non-zero exit is a result like any other; only the time limit cut the
    command short before it could report one.
    """
    return bool(notification.timed_out)


def render_background_completed(
    notification: BackgroundNotification,
    *,
    width: int,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render one append-only background Bash completion in compact & expanded shapes."""
    label = f"Bash [{notification.command_id}]"
    duration_text = format_duration(notification.duration_ms, always=True) or "0ms"
    non_zero = isinstance(notification.exit_code, int) and notification.exit_code != 0
    if notification.terminated_by_user:
        icon, icon_key = "⊘ ", "warning"
        status_spans: list[tuple[str, str]] = [("stopped", "warning")]
    elif notification.timed_out:
        icon, icon_key = "⊘ ", "warning"
        status_spans = [("timed out", "warning")]
    elif non_zero:
        icon, icon_key = f"{TOOL_NEGATIVE_MARK} ", "tool"
        status_spans = [(f"exit {notification.exit_code}", "detail")]
    else:
        icon, icon_key = "✓ ", "tool_ok"
        status_spans = [("exit 0", "detail")]
    if notification.truncated:
        status_spans.extend([(" · ", "detail"), ("truncated", "warning")])

    summary_plain = "".join(text for text, _ in status_spans)
    tail_plain = f" · {summary_plain} · {duration_text}"
    fixed = cell_len(f"{icon}{label} ") + cell_len(tail_plain)
    cmd = clip_cells(one_line(notification.command), _target_budget(width, fixed))

    parts: list[tuple[str, str | Style | None]] = [
        (icon, icon_key),
        (label, _name_style(style_for) or "tool"),
    ]
    if cmd:
        parts.extend([(" ", ""), (cmd, "")])
    parts.append((" · ", "detail"))
    parts.extend(status_spans)
    parts.extend([(" · ", "detail"), (duration_text, "detail")])
    head = styled_row(parts, style_for=style_for)

    compact_rows: list[RenderedRow] = [head]
    if not notification.terminated_by_user and (notification.timed_out or non_zero):
        excerpt = first_error_excerpt(
            notification.stdout, notification.stderr, notification.note
        )
        if excerpt:
            compact_rows.append(
                tree_row(
                    "  ╰─ ",
                    [(clip_cells(one_line(excerpt), max(20, width - 5)), icon_key)],
                    style_for=style_for,
                )
            )

    synthetic_entry: dict[str, Any] = {
        "name": "Bash",
        "arguments": {"command": notification.command},
        "envelope": {
            "ok": True,
            "data": {
                "command_id": notification.command_id,
                "pid": notification.pid,
                "exit_code": notification.exit_code,
                "stdout": notification.stdout,
                "stderr": notification.stderr,
                "timed_out": notification.timed_out,
                "truncated": notification.truncated,
                **({"note": notification.note} if notification.note else {}),
            },
        },
    }
    detail_rows = render_tool_detail_rows(
        synthetic_entry,
        ok=True,
        error_code=None,
        duration_text=duration_text,
        style_for=style_for,
    )
    return compact_rows, [head, *detail_rows]


def render_background_cancelled(
    info: BackgroundCommandInfo,
    *,
    width: int,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    """Render a background command terminated when its spawning turn was cancelled."""
    label = f"Bash [{info.command_id}]"
    duration_text = format_duration(info.elapsed_ms(), always=True) or "0ms"
    tail = f" · cancelled · {duration_text}"
    fixed = cell_len(f"⊘ {label} ") + cell_len(tail)
    cmd = clip_cells(one_line(info.command), _target_budget(width, fixed))
    parts: list[tuple[str, str | Style | None]] = [
        ("⊘ ", "warning"),
        (label, _name_style(style_for) or "tool"),
    ]
    if cmd:
        parts.extend([(" ", ""), (cmd, "")])
    parts.extend(
        [(" · ", "detail"), ("cancelled", "warning"), (" · ", "detail"), (duration_text, "detail")]
    )
    return [styled_row(parts, style_for=style_for)]


# ---- Goal verification renderers (unified visual hierarchy) -----------------


def render_goal_check_running(
    index: int,
    total: int,
    command: str,
    *,
    width: int,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    label = f"check [{index}/{total}]"
    fixed = cell_len(f"◌ {label}  …")
    cmd = clip_cells(one_line(command), _target_budget(width, fixed))
    return [
        styled_row(
            [
                ("◌ ", "tool_running"),
                (label, _name_style(style_for) or "tool"),
                (" ", ""),
                (cmd, ""),
                (" …", "detail"),
            ],
            style_for=style_for,
        )
    ]


def render_goal_check_cancelled(
    index: int,
    total: int,
    command: str,
    *,
    width: int,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    label = f"check [{index}/{total}]"
    fixed = cell_len(f"⊘ {label}  · cancelled")
    cmd = clip_cells(one_line(command), _target_budget(width, fixed))
    return [
        styled_row(
            [
                ("⊘ ", "warning"),
                (label, _name_style(style_for) or "tool"),
                (" ", ""),
                (cmd, ""),
                (" · ", "detail"),
                ("cancelled", "warning"),
            ],
            style_for=style_for,
        )
    ]


def render_goal_check_finished(
    index: int,
    total: int,
    outcome: CheckOutcome,
    *,
    width: int,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render one Goal deterministic check result in compact and expanded shapes."""
    label = f"check [{index}/{total}]"
    duration_text = format_duration(outcome.duration_ms, always=True) or "0ms"
    status_label = (
        "ok"
        if outcome.passed
        else ("timed out" if outcome.timed_out else f"exit {outcome.exit_code}")
    )
    tail_plain = f" · {status_label} · {duration_text}"
    fixed = cell_len(f"✓ {label} ") + cell_len(tail_plain)
    cmd = clip_cells(one_line(outcome.command), _target_budget(width, fixed))
    icon = "✓ " if outcome.passed else "✗ "
    icon_key = "tool_ok" if outcome.passed else "tool_error"
    status_key = "detail" if outcome.passed else "tool_error"
    head = styled_row(
        [
            (icon, icon_key),
            (label, _name_style(style_for) or "tool"),
            (" ", ""),
            (cmd, ""),
            (" · ", "detail"),
            (status_label, status_key),
            (" · ", "detail"),
            (duration_text, "detail"),
        ],
        style_for=style_for,
    )

    compact_rows: list[RenderedRow] = [head]
    if not outcome.passed:
        excerpt = first_error_excerpt(outcome.stdout_excerpt, outcome.stderr_excerpt)
        if excerpt:
            compact_rows.append(
                tree_row(
                    "  ╰─ ",
                    [(clip_cells(one_line(excerpt), max(20, width - 5)), "error")],
                    style_for=style_for,
                )
            )

    detail_rows: list[RenderedRow] = [
        kv_row(
            "  ├─ ",
            "cmd",
            clip_label(one_line(outcome.command), TOOL_DETAIL_DISPLAY_BYTES),
            value_key="",
            style_for=style_for,
        )
    ]
    if outcome.stdout_excerpt.strip():
        detail_rows.extend(
            render_stream_section(
                "stdout", outcome.stdout_excerpt, body_key="note", style_for=style_for
            )
        )
    if outcome.stderr_excerpt.strip():
        detail_rows.extend(
            render_stream_section(
                "stderr", outcome.stderr_excerpt, body_key="error", style_for=style_for
            )
        )
    if not outcome.stdout_excerpt.strip() and not outcome.stderr_excerpt.strip():
        detail_rows.append(tree_row("  ├─ ", [("(no output)", "detail")], style_for=style_for))
    footer_bits: list[tuple[str, str | Style | None]] = [
        (status_label, status_key),
        (" · ", "detail"),
        (duration_text, "detail"),
    ]
    if outcome.truncated:
        footer_bits.extend([(" · ", "detail"), ("output truncated", "warning")])
    detail_rows.append(tree_row("  ╰─ ", footer_bits, style_for=style_for))
    return compact_rows, [head, *detail_rows]


def render_goal_review_running(*, style_for: StyleLookup) -> list[RenderedRow]:
    return [
        styled_row(
            [
                ("◌ ", "tool_running"),
                ("review", _name_style(style_for) or "tool"),
                (" verifying workspace …", "detail"),
            ],
            style_for=style_for,
        )
    ]


def render_goal_review_cancelled(*, style_for: StyleLookup) -> list[RenderedRow]:
    return [
        styled_row(
            [
                ("⊘ ", "warning"),
                ("review", _name_style(style_for) or "tool"),
                (" · ", "detail"),
                ("cancelled", "warning"),
            ],
            style_for=style_for,
        )
    ]


def render_goal_review_verdict(
    verdict: ReviewVerdict,
    *,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render a Goal reviewer verdict in compact and expanded shapes."""
    if verdict.verdict == "achieved":
        icon, key = "✓ ", "success"
    elif verdict.verdict == "blocked":
        icon, key = "✗ ", "error"
    else:
        icon, key = "● ", "warning"
    head = styled_row(
        [
            (icon, key),
            (f"review [{verdict.verdict}]", key),
            (" · ", "detail"),
            (verdict.summary, "" if verdict.verdict != "blocked" else "error"),
        ],
        style_for=style_for,
    )

    gaps = list(verdict.gaps[:5])
    more_gaps = max(0, len(verdict.gaps) - 5)
    evidences = list(verdict.evidence[:5])

    def _gap_rows(*, has_following: bool) -> list[RenderedRow]:
        rows: list[RenderedRow] = []
        total = len(gaps) + (1 if more_gaps else 0)
        for idx, gap in enumerate(gaps):
            is_last = (idx == total - 1) and not has_following
            branch = "  ╰─ " if is_last else "  ├─ "
            rows.append(kv_row(branch, "gap", gap, value_key=key, style_for=style_for))
        if more_gaps:
            branch = "  ╰─ " if not has_following else "  ├─ "
            rows.append(
                tree_row(branch, [(f"… +{more_gaps} more", "detail")], style_for=style_for)
            )
        return rows

    compact = [head, *_gap_rows(has_following=False)]
    if not evidences:
        return compact, compact
    expanded = [head, *_gap_rows(has_following=True)]
    for idx, item in enumerate(evidences):
        branch = "  ╰─ " if idx == len(evidences) - 1 else "  ├─ "
        expanded.append(
            kv_row(
                branch,
                "evidence",
                clip_utf8(item, 160),
                value_key="detail",
                style_for=style_for,
            )
        )
    return compact, expanded


# ---- turn file-change summary -----------------------------------------------

#: Maximum files shown in the compact change summary before folding.
MAX_VISIBLE_FILES = 6
#: Number of leading files kept when folding a longer change list.
_FOLDED_FILES_HEAD = 5
#: Left rail shared with ActivityGroup so the block reads as TUI chrome.
_FILES_RAIL = "  │ "
#: Minimum cells reserved for the path column before showing diff stats.
_MIN_FILE_PATH_CELLS = 8

_CHANGE_BADGES: dict[str, tuple[str, str]] = {
    "created": ("A", "tool_ok"),
    "modified": ("M", "warning"),
    "deleted": ("D", "tool_error"),
}


def _file_badge(change: str, style_for: StyleLookup) -> tuple[str, Style | None]:
    letter, key = _CHANGE_BADGES.get(change, (change[:1].upper() or "?", "note"))
    base = style_for(key)
    return letter, (base + Style(bold=True) if base is not None else None)


def _path_spans(path: str) -> list[tuple[str, str | Style | None]]:
    if "/" in path:
        directory, name = path.rsplit("/", 1)
        if name:
            return [(directory + "/", "detail"), (name, "")]
    return [(path, "")]


def _stat_spans(added: int, removed: int) -> list[tuple[str, str | Style | None]]:
    spans: list[tuple[str, str | Style | None]] = []
    if added > 0:
        spans.append((f"+{added}", "tool_ok"))
    if removed > 0:
        if spans:
            spans.append((" ", "detail"))
        spans.append((f"-{removed}", "tool_error"))
    return spans


def _stat_width(added: int, removed: int) -> int:
    if added <= 0 and removed <= 0:
        return 0
    parts: list[str] = []
    if added > 0:
        parts.append(f"+{added}")
    if removed > 0:
        parts.append(f"-{removed}")
    return len(" ".join(parts))


def _render_file_items(
    items: list[tuple[str, str, int, int]],
    *,
    width: int,
    style_for: StyleLookup,
) -> list[RenderedRow]:
    prefix_cells = cell_len(_FILES_RAIL) + 3  # rail + "<badge>  "
    avail = max(1, width - prefix_cells)
    max_stat = max((_stat_width(a, r) for _, _, a, r in items), default=0)
    show_stats = max_stat > 0 and avail >= max_stat + 2 + _MIN_FILE_PATH_CELLS
    path_budget = avail - max_stat - 2 if show_stats else avail
    shown_paths = [clip_cells(path, path_budget, from_left=True) for path, _, _, _ in items]
    align_width = max((cell_len(p) for p in shown_paths), default=0) if show_stats else 0

    rows: list[RenderedRow] = []
    for ( _, change, added, removed), shown in zip(items, shown_paths):
        letter, badge_style = _file_badge(change, style_for)
        parts: list[tuple[str, str | Style | None]] = [
            (_FILES_RAIL, "border"),
            (letter, badge_style),
            ("  ", ""),
            *_path_spans(shown),
        ]
        if show_stats and (added > 0 or removed > 0):
            pad = max(2, align_width - cell_len(shown) + 2)
            parts.append((" " * pad, ""))
            parts.extend(_stat_spans(added, removed))
        rows.append(styled_row(parts, style_for=style_for))
    return rows


def render_files_changed(
    files: Sequence[Any],
    *,
    width: int,
    style_for: StyleLookup,
    diff_stats: dict[str, tuple[int, int]] | None = None,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render a restrained, left-railed file-change summary block.

    Returns ``(closed_rows, opened_rows)``. Lists up to :data:`MAX_VISIBLE_FILES`
    are identical in both views; longer lists fold to the first five entries
    with a ``ctrl+o`` expansion hint.
    """
    items: list[tuple[str, str, int, int]] = []
    stats_map = diff_stats or {}
    for entry in files:
        if isinstance(entry, dict):
            path = str(entry.get("path") or "")
            change = str(entry.get("change") or "modified")
        else:
            path = str(getattr(entry, "path", "") or "")
            change = str(getattr(entry, "change", "") or "modified")
        if not path:
            continue
        added, removed = stats_map.get(path, (0, 0))
        items.append((path, change, added, removed))
    if not items:
        return [], []

    header = styled_row(
        [(f"Changed {plural(len(items), 'file')}", "note")],
        style_for=style_for,
    )
    opened = [header, *_render_file_items(items, width=width, style_for=style_for)]
    if len(items) <= MAX_VISIBLE_FILES:
        return opened, opened

    hidden = len(items) - _FOLDED_FILES_HEAD
    summary = f"… and {hidden} more"
    hint = "  (ctrl+o)"
    tail_budget = max(1, width - cell_len(_FILES_RAIL))
    if cell_len(summary) + cell_len(hint) <= tail_budget:
        tail_parts: list[tuple[str, str | Style | None]] = [
            (_FILES_RAIL, "border"),
            (summary, "detail"),
            (hint, "detail"),
        ]
    else:
        tail_parts = [
            (_FILES_RAIL, "border"),
            (clip_cells(summary, tail_budget), "detail"),
        ]
    closed = [
        header,
        *_render_file_items(items[:_FOLDED_FILES_HEAD], width=width, style_for=style_for),
        styled_row(tail_parts, style_for=style_for),
    ]
    return closed, opened


__all__ = [
    "DURATION_DISPLAY_MIN_MS",
    "MAX_VISIBLE_FILES",
    "TOOL_DETAIL_DISPLAY_BYTES",
    "TOOL_HANDOFF_MARK",
    "TOOL_NEGATIVE_MARK",
    "TOOL_RESULT_DISPLAY_BYTES",
    "clip_utf8",
    "format_duration",
    "has_negative_outcome",
    "is_background_interrupted",
    "is_tool_interrupted",
    "render_background_cancelled",
    "render_background_completed",
    "render_files_changed",
    "render_goal_check_cancelled",
    "render_goal_check_finished",
    "render_goal_check_running",
    "render_goal_review_cancelled",
    "render_goal_review_running",
    "render_goal_review_verdict",
    "render_tool_cancelled",
    "render_tool_finished",
    "render_tool_running",
]
