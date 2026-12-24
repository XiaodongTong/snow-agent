"""Text rendering of the ``task list`` cards: status pills, header rule and the
per-state summary. Pure formatting of task views; no I/O beyond the stdout
colour probe."""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone

from ..core.model_selection import list_model_label
from .render import stdout_is_tty

DISPLAY_PLACEHOLDER = "--"


def format_task_time(value: str | None) -> str:
    """Local MM-DD/HH:mm, or '--' when the stored timestamp is missing."""
    if not value or not isinstance(value, str):
        return DISPLAY_PLACEHOLDER
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return DISPLAY_PLACEHOLDER
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # the store records UTC
    return moment.astimezone().strftime("%m-%d/%H:%M")


def format_task_plan(task: dict) -> str:
    """The persisted plan path string, or the placeholder when there is none."""
    return task.get("source_path") or DISPLAY_PLACEHOLDER


_TASK_BADGE_WIDTH = 11


_TASK_BODY_INDENT = " " * (2 + 2 + 2 + _TASK_BADGE_WIDTH + 2)  # "  01  <11-wide>  "


_TASK_LIST_PLAIN_WIDTH = 74


_STATE_SUMMARY_ORDER = {
    "queue": ("running", "queued", "paused"),
    "failed": ("failed", "blocked", "unknown"),
    "history": ("completed", "cancelled"),
}


def task_list_palette() -> dict[str, str]:
    """SGR prefixes; empty unless stdout is a TTY and NO_COLOR is unset."""
    if not stdout_is_tty() or os.environ.get("NO_COLOR", "") != "":
        return {}
    return {
        "reset": "\x1b[0m",
        "bold": "\x1b[1m",
        "dim": "\x1b[2m",
        "untitled": "\x1b[2;3m",
        "agent": "\x1b[38;5;146m",
        "pill_running": "\x1b[1;38;5;123;48;5;23m",
        "pill_queued": "\x1b[38;5;153;48;5;24m",
        "pill_completed": "\x1b[38;5;120;48;5;22m",
        "pill_paused": "\x1b[38;5;222;48;5;58m",
        "pill_unknown": "\x1b[38;5;222;48;5;58m",
        "pill_failed": "\x1b[1;38;5;210;48;5;52m",
        "pill_blocked": "\x1b[1;38;5;210;48;5;52m",
        "pill_cancelled": "\x1b[38;5;210;48;5;238m",
        "fg_running": "\x1b[38;5;80m",
        "fg_queued": "\x1b[38;5;75m",
        "fg_completed": "\x1b[38;5;77m",
        "fg_paused": "\x1b[38;5;215m",
        "fg_unknown": "\x1b[38;5;215m",
        "fg_failed": "\x1b[38;5;203m",
        "fg_blocked": "\x1b[38;5;203m",
        "fg_cancelled": "\x1b[38;5;203m",
    }


def paint(palette: dict[str, str], key: str, text: str) -> str:
    """Wrap text in one SGR style; plain passthrough when colors are off."""
    if not palette:
        return text
    return palette[key] + text + palette["reset"]


def _task_list_width(palette: dict[str, str]) -> int:
    """Header rule width: terminal-aware on TTY, deterministic in plain text."""
    if not palette:
        return _TASK_LIST_PLAIN_WIDTH
    columns = shutil.get_terminal_size((_TASK_LIST_PLAIN_WIDTH + 4, 24)).columns
    return max(56, min(columns - 4, 84))


def _task_badge(state: str, palette: dict[str, str]) -> str:
    """Fixed-width left status badge: tinted pill on TTY, [state] in plain text."""
    if not palette:
        return f"[{state}]".ljust(_TASK_BADGE_WIDTH)
    pill_key = f"pill_{state}" if f"pill_{state}" in palette else "pill_unknown"
    return paint(palette, pill_key, f" {state:^9} ")


def _task_stage_detail(task: dict) -> str | None:
    """Stage for the metadata line, omitting stages that add no information."""
    state = task.get("state") or "unknown"
    stage = task.get("stage") or ""
    if not stage or state == "completed":
        return None
    if state == "queued" and stage == "preflight" and not task.get("started_at"):
        return None
    return stage


def _task_local_moment(value: str | None) -> datetime | None:
    """The local wall-clock moment for a stored UTC timestamp, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # the store records UTC
    return moment.astimezone()


def _format_task_duration(seconds: int) -> str:
    """Monotonic coarse duration: <1m, Nm, Xh or XhYm (no zero minutes)."""
    if seconds < 60:
        return "<1m"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h" if rest == 0 else f"{hours}h{rest}m"


def _task_time_window(task: dict) -> str | None:
    """Compact local-time interval for one card's second line, or None before start."""
    started = _task_local_moment(task.get("started_at"))
    terminal = _task_local_moment(task.get("terminal_at"))
    if started is not None and terminal is not None:
        end = terminal.strftime("%H:%M") if started.date() == terminal.date() else (
            terminal.strftime("%m-%d %H:%M")
        )
        window = f"{started.strftime('%m-%d %H:%M')} → {end}"
        if terminal >= started:
            window += f" ({_format_task_duration(int((terminal - started).total_seconds()))})"
        return window
    if started is not None:
        suffix = "…" if task.get("state") == "running" else "--"
        return f"{started.strftime('%m-%d %H:%M')} → {suffix}"
    if terminal is not None:
        return f"-- → {terminal.strftime('%m-%d %H:%M')}"
    return None


def task_list_header_lines(
    view: str, tasks: list[dict], palette: dict[str, str]
) -> list[str]:
    """View banner with task count, per-state summary, and a hairline rule."""
    view_label = view.upper()
    count_word = "task" if len(tasks) == 1 else "tasks"
    count_label = f"{len(tasks)} {count_word}"
    left_plain = f"{view_label} · {count_label}"
    left_styled = (
        f"{paint(palette, 'bold', view_label)}"
        f"{paint(palette, 'dim', f' · {count_label}')}"
    )

    counts: dict[str, int] = {}
    for task in tasks:
        state = task.get("state") or "unknown"
        counts[state] = counts.get(state, 0) + 1
    ordered_states = [
        state for state in _STATE_SUMMARY_ORDER.get(view, ()) if state in counts
    ]
    for state in counts:
        if state not in ordered_states:
            ordered_states.append(state)

    summary_plain_parts = [f"{counts[state]} {state}" for state in ordered_states]
    summary_styled_parts = [
        paint(
            palette,
            f"fg_{state}" if f"fg_{state}" in palette else "fg_unknown",
            f"{counts[state]} {state}",
        )
        for state in ordered_states
    ]
    sep = paint(palette, "dim", " · ")
    right_plain = " · ".join(summary_plain_parts)
    right_styled = sep.join(summary_styled_parts)

    rule_width = max(_task_list_width(palette), len(left_plain) + 2 + len(right_plain))
    gap = " " * max(2, rule_width - len(left_plain) - len(right_plain))
    return [
        f"  {left_styled}{gap}{right_styled}",
        f"  {paint(palette, 'dim', '─' * rule_width)}",
    ]


def task_card_lines(task: dict, position: int, palette: dict[str, str]) -> list[str]:
    """Two-or-three line task block with a left status column and straight title edge.

    Line 1: zero-padded page ordinal, fixed-width status badge, task title.
    Line 2: task id, agent, optional model pin, stage/time/[archived], joined by ' · '.
    Line 3: '↳ PATH' in dim style, only when the task carries a plan path.
    """
    state = task.get("state") or "unknown"
    title = task.get("title")
    title_styled = (
        paint(palette, "bold", title)
        if title
        else paint(palette, "untitled", "(no title)")
    )
    head = (
        f"  {paint(palette, 'dim', f'{position:02d}')}"
        f"  {_task_badge(state, palette)}"
        f"  {title_styled}"
    )

    meta_parts = [
        paint(palette, "dim", task["task_id"]),
        paint(palette, "agent", task.get("agent") or DISPLAY_PLACEHOLDER),
    ]
    model_label = list_model_label(task)
    if model_label:
        meta_parts.append(paint(palette, "dim", model_label))
    stage = _task_stage_detail(task)
    if stage is not None:
        meta_parts.append(paint(palette, "dim", stage))
    if task.get("error_code"):
        meta_parts.append(task["error_code"])
    window = _task_time_window(task)
    if window is not None:
        meta_parts.append(paint(palette, "dim", window))
    if task.get("archived"):
        meta_parts.append(paint(palette, "dim", "[archived]"))
    sep = paint(palette, "dim", " · ")
    lines = [head, f"{_TASK_BODY_INDENT}{sep.join(meta_parts)}"]

    source_path = task.get("source_path")
    if source_path:
        lines.append(f"{_TASK_BODY_INDENT}{paint(palette, 'dim', f'↳ {source_path}')}")
    occupied = task.get("workspace_occupied")
    if occupied:
        holder = occupied.get("holder") or {}
        waiting = (
            f"↳ waiting for {holder.get('config_dir')}"
            f" (daemon pid {holder.get('daemon_pid')}, task {holder.get('task_id')})"
        )
        lines.append(f"{_TASK_BODY_INDENT}{paint(palette, 'dim', waiting)}")
    return lines
