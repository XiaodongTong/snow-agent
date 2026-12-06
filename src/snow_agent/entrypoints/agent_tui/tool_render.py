"""Compact tool-call and Goal verification rendering for the inline TUI.

Pure Rich presentation helpers with no Textual dependency and no filesystem
access: renders running, finished and cancelled tool rows plus Goal check and
review rows in a restrained, unified hierarchy. Expanded (``ctrl+o``) tree
details and Diff / stream previews live in :mod:`tool_detail`.
"""

from __future__ import annotations

from typing import Any

from rich.cells import cell_len
from rich.style import Style

from ...core.agent_background import BackgroundCommandInfo, BackgroundNotification
from ...core.agent_goal import CheckOutcome, ReviewVerdict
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


def is_tool_failure(name: str, ok: bool, envelope: dict[str, Any] | None) -> bool:
    """Whether a finished tool call represents a failure or error state.

    Bash returns ``ok: True`` even on non-zero exit codes or timeouts; both
    are treated as error states for visual styling and ``final-only`` visibility.
    A backgrounded Bash call is still running, never a failure.
    """
    if not ok:
        return True
    if name == "Bash" and isinstance(envelope, dict):
        data = envelope.get("data")
        if isinstance(data, dict):
            if data.get("backgrounded"):
                return False
            if data.get("timed_out"):
                return True
            exit_code = data.get("exit_code")
            if isinstance(exit_code, int) and exit_code != 0:
                return True
    return False


# ---- target extraction and compact summaries --------------------------------


def _read_range_label(path: str, args: dict[str, Any], data: dict[str, Any] | None) -> str:
    start = args.get("start_line")
    count = args.get("line_count")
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
        path = (data.get("path") if data else None) or args.get("path")
        if isinstance(path, str) and path:
            return clip_cells(_read_range_label(path, args, data), max_cells, from_left=True)
        return ""
    if name in ("Edit", "Write"):
        path = (data.get("path") if data else None) or args.get("path")
        if isinstance(path, str) and path:
            return clip_cells(path, max_cells, from_left=True)
        return ""
    if name == "Glob":
        pattern = args.get("pattern")
        return clip_cells(pattern, max_cells) if isinstance(pattern, str) and pattern else ""
    if name == "Grep":
        query = args.get("query")
        pattern = args.get("pattern")
        if isinstance(query, str) and query:
            q_label = f"/{query}/" if args.get("regex") else f'"{query}"'
            text = f"{q_label} in {pattern}" if isinstance(pattern, str) and pattern else q_label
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
    if name == "Skill":
        skill_name = args.get("name") or (data.get("name") if data else None)
        file_name = args.get("file") or (data.get("file") if data else None)
        if isinstance(skill_name, str) and skill_name:
            label = (
                f"{skill_name} ({file_name})"
                if isinstance(file_name, str) and file_name
                else skill_name
            )
            return clip_cells(label, max_cells)
        return "list"
    if name == "SkillCreate":
        skill_name = args.get("name") or (data.get("name") if data else None)
        layer = args.get("target") or (data.get("target") if data else None)
        if isinstance(skill_name, str) and skill_name:
            label = f"{skill_name} [{layer}]" if isinstance(layer, str) and layer else skill_name
            return clip_cells(label, max_cells)
        return ""
    if name == "Subagent":
        role = (data or {}).get("role") or args.get("role")
        return clip_cells(one_line(role), max_cells) if isinstance(role, str) else ""
    if name == "Snow":
        op = args.get("operation")
        if not isinstance(op, str) or not op:
            return ""
        pieces = [op]
        if isinstance(args.get("agent"), str) and args["agent"]:
            pieces.append(args["agent"])
        if isinstance(args.get("task_id"), str) and args["task_id"]:
            pieces.append(args["task_id"])
        elif isinstance(args.get("title"), str) and args["title"]:
            pieces.append(f'"{one_line(args["title"])}"')
        elif isinstance(args.get("file"), str) and args["file"]:
            pieces.append(args["file"])
        elif isinstance(args.get("view"), str) and args["view"]:
            pieces.append(args["view"])
        host = args.get("host")
        if isinstance(host, str) and host and host != "local":
            pieces.append(f"@{host}")
        return clip_cells(" ".join(pieces), max_cells)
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
            code = str(err.get("code")) if err and err.get("code") else "failed"
        return [(f"failed ({code})", "tool_error")]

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
            file_count = len(
                {
                    item.get("path")
                    for item in matches
                    if isinstance(item, dict) and item.get("path")
                }
            )
            if matches and file_count:
                summary = f"{plural(len(matches), 'match', 'matches')} in {plural(file_count, 'file')}"
            else:
                summary = plural(len(matches), "match", "matches")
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
            spans.append(("timed out", "tool_error"))
        elif isinstance(exit_code, int) and exit_code != 0:
            spans.append((f"exit {exit_code}", "tool_error"))
        elif isinstance(exit_code, int):
            spans.append(("exit 0", "detail"))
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

    if name == "Skill":
        skills = data.get("skills")
        if isinstance(skills, list):
            text = plural(len(skills), "skill")
            skipped = data.get("skipped")
            if isinstance(skipped, list) and skipped:
                text += f" · {len(skipped)} skipped"
            return [(text, "detail")]
        source = data.get("source")
        return [(f"loaded [{source}]", "detail")] if isinstance(source, str) and source else [("loaded", "detail")]

    if name == "SkillCreate":
        files = data.get("files")
        if isinstance(files, list):
            return [(f"created · {plural(len(files), 'file')}", "detail")]
        return [("created", "detail")]

    if name == "Subagent":
        return [(str(data.get("status", "ok")), "detail")]

    if name == "Snow":
        if isinstance(data.get("tasks"), list):
            return [(plural(len(data["tasks"]), "task"), "detail")]
        if isinstance(data.get("targets"), list):
            return [(plural(len(data["targets"]), "target"), "detail")]
        if isinstance(data.get("submission"), dict):
            sub = data["submission"]
            tid = sub.get("task_id") or (
                sub.get("task", {}).get("id") if isinstance(sub.get("task"), dict) else None
            )
            return [(f"queued {tid}" if tid else "submitted", "detail")]
        if isinstance(data.get("daemon"), dict):
            running = data["daemon"].get("running")
            if isinstance(running, bool):
                return [("running" if running else "stopped", "detail")]
        if isinstance(data.get("task"), dict):
            status = data["task"].get("status")
            if isinstance(status, str) and status:
                return [(status, "detail")]
        return [("ok", "tool_ok")]

    return [("ok", "tool_ok")]


def _compact_failure_reason(entry: dict[str, Any], *, ok: bool, width: int) -> str | None:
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
    fixed = cell_len(f"◌ {name}  …")
    target = _tool_target(
        name, entry.get("arguments"), None, max_cells=_target_budget(width, fixed)
    )
    parts: list[tuple[str, str | Style | None]] = [
        ("◌ ", "tool_running"),
        (name, _name_style(style_for) or "tool"),
    ]
    if target:
        parts.extend([(" ", ""), (target, "")])
    parts.append((" …", "detail"))
    head = styled_row(parts, style_for=style_for)
    detail = render_args_rows(
        entry, skip_keys=frozenset({"content", "old_text", "new_text"}), style_for=style_for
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
    """Render a finished tool call in compact and expanded (``ctrl+o``) shapes."""
    name = str(entry.get("name", ""))
    envelope = entry.get("envelope")
    data = data_dict(envelope)
    backgrounded = bool(ok and name == "Bash" and data and data.get("backgrounded"))
    failed = is_tool_failure(name, ok, envelope)
    summary_spans = _compact_summary_spans(entry, ok=ok, error_code=error_code)
    duration_text = format_duration(duration_ms)

    summary_plain = "".join(text for text, _ in summary_spans)
    tail_plain = f" · {summary_plain}" + (f" · {duration_text}" if duration_text else "")
    fixed = cell_len(f"✓ {name} ") + cell_len(tail_plain)
    target = _tool_target(
        name, entry.get("arguments"), envelope, max_cells=_target_budget(width, fixed)
    )

    if backgrounded:
        icon, icon_key = "⟳ ", "warning"
    elif failed:
        icon, icon_key = "✗ ", "tool_error"
    else:
        icon, icon_key = "✓ ", "tool_ok"
    parts: list[tuple[str, str | Style | None]] = [
        (icon, icon_key),
        (name, _name_style(style_for) or "tool"),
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
    elif failed:
        reason = _compact_failure_reason(entry, ok=ok, width=width)
        if reason:
            compact_rows.append(tree_row("  ╰─ ", [(reason, "error")], style_for=style_for))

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


def is_background_failure(notification: BackgroundNotification) -> bool:
    """Whether a finished background command is an error/timeout state."""
    if notification.terminated_by_user:
        return False
    if notification.timed_out:
        return True
    return isinstance(notification.exit_code, int) and notification.exit_code != 0


def render_background_completed(
    notification: BackgroundNotification,
    *,
    width: int,
    style_for: StyleLookup,
) -> tuple[list[RenderedRow], list[RenderedRow]]:
    """Render one append-only background Bash completion in compact & expanded shapes."""
    label = f"Bash [{notification.command_id}]"
    duration_text = format_duration(notification.duration_ms, always=True) or "0ms"
    failed = is_background_failure(notification)
    if notification.terminated_by_user:
        icon, icon_key = "⊘ ", "warning"
        status_spans: list[tuple[str, str]] = [("stopped", "warning")]
    elif notification.timed_out:
        icon, icon_key = "✗ ", "tool_error"
        status_spans = [("timed out", "tool_error")]
    elif isinstance(notification.exit_code, int) and notification.exit_code != 0:
        icon, icon_key = "✗ ", "tool_error"
        status_spans = [(f"exit {notification.exit_code}", "tool_error")]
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
    if failed:
        excerpt = first_error_excerpt(
            notification.stdout, notification.stderr, notification.note
        )
        if excerpt:
            compact_rows.append(
                tree_row(
                    "  ╰─ ",
                    [(clip_cells(one_line(excerpt), max(20, width - 5)), "error")],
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


__all__ = [
    "DURATION_DISPLAY_MIN_MS",
    "TOOL_DETAIL_DISPLAY_BYTES",
    "TOOL_RESULT_DISPLAY_BYTES",
    "clip_utf8",
    "format_duration",
    "is_background_failure",
    "is_tool_failure",
    "render_background_cancelled",
    "render_background_completed",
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
