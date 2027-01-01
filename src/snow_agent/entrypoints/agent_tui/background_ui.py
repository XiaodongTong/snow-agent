"""Background Bash command UI: live dock strip, ``/bg`` modal and commands.

Aligns with mainstream CLI agents (Cursor CLI / Antigravity CLI) while staying
native to snow-agent's inline TUI:

- A compact live strip (``#bg-view``) above the composer lists running
  background commands with spinner, id, command preview, elapsed time and
  ``/bg`` entry point (hidden whenever nothing is running).
- ``/bg`` opens an interactive :class:`BackgroundProcessScreen` inline card
  showing running and recent background commands with a live-updating output
  preview pane and one-key stop (``k`` / ``x``) or full transcript dump
  (``enter``). Works even while a turn is running.
- ``/bg list``, ``/bg show <id>`` and ``/bg stop <id|all>`` provide fast
  command-line shortcuts directly into the append-only transcript.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from time import monotonic
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.css.query import NoMatches
from textual.widgets import OptionList, Static

from ...core.agent_background import BackgroundCommandInfo, SubagentInfo
from .inline_card import InlineCardScreen, ListCard, PickerList, PickerOption
from .palette import SNOW_COLORS
from .presentation import SEPARATOR, detail_rows, muted
from .status import SPINNER_FRAMES, STATUS_TICK_SECONDS
from .tool_detail import clip_cells, clip_line_chars, one_line
from .tool_render import TOOL_HANDOFF_MARK, TOOL_NEGATIVE_MARK, format_duration

#: Refresh cadence (seconds) for live output & elapsed time inside ``/bg``.
_PREVIEW_TICK_SECONDS = 0.5
#: Tail lines shown in the live preview pane of the ``/bg`` card.
_PREVIEW_TAIL_LINES = 8
#: Maximum lines shown in the transcript dump (``/bg show`` / enter).
_SHOW_OUTPUT_LINES = 40
#: Maximum running commands displayed in the live strip above the composer.
_STRIP_MAX_ROWS = 2


def _status_badge(info: BackgroundCommandInfo, *, frame: str | None = None) -> tuple[str, str, str]:
    """Return ``(icon, label, color_key)`` for one background command.

    Stated like the transcript row of the same command: a non-zero exit is a
    result the model handled, and only a command the time limit cut short is
    pointed out. A running command shows ``frame`` when the caller animates.
    """
    if info.status == "running":
        return frame or TOOL_HANDOFF_MARK, "running", "warning"
    if info.status == "timed_out":
        return "⊘", "timed out", "warning"
    if info.status == "stopped":
        return "⊘", "stopped", "warning"
    if info.status == "cancelled":
        return "⊘", "cancelled", "warning"
    if isinstance(info.exit_code, int) and info.exit_code != 0:
        return TOOL_NEGATIVE_MARK, f"exit {info.exit_code}", "tool"
    return "✓", "exit 0", "success"


def _elapsed_clock(ms: int) -> str:
    """Compact ``m:ss`` or ``h:mm:ss`` elapsed display for running commands."""
    total_seconds = max(0, ms // 1000)
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def format_subagent_strip(
    running: Sequence[SubagentInfo],
    *,
    width: int,
    frame_index: int = 0,
    frames: str = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
) -> Text | None:
    """Format running background subagents above the composer; ``None`` when empty."""
    if not running:
        return None
    avail = max(20, width - 4)
    out = Text()
    for index, info in enumerate(running):
        if index:
            out.append("\n")
        frame = frames[(frame_index + index) % len(frames)] if frames else "⟳"
        elapsed = _elapsed_clock(info.elapsed_ms())
        tail = f" · {elapsed}"
        prefix = f"{frame} {info.display_id}  "
        raw_label = one_line(info.title) if info.title else info.role
        label_budget = max(8, avail - cell_len(prefix) - cell_len(tail))
        label = clip_cells(raw_label, label_budget)
        out.append(f"{frame} ", style=SNOW_COLORS["accent"])
        out.append(info.display_id, style=f"bold {SNOW_COLORS['tool']}")
        out.append("  ", style="")
        out.append(label, style=SNOW_COLORS["tool"])
        out.append(tail, style=SNOW_COLORS["note"])
    return out


def format_bg_strip(
    running: Sequence[BackgroundCommandInfo],
    *,
    width: int,
    frame: str = "⟳",
) -> Text | None:
    """Format the compact live strip above the composer; ``None`` when empty."""
    if not running:
        return None
    avail = max(20, width - 4)
    out = Text()
    visible = running[:_STRIP_MAX_ROWS]
    for index, info in enumerate(visible):
        if index:
            out.append("\n")
        elapsed = _elapsed_clock(info.elapsed_ms())
        hint = " · /bg" if index == 0 else ""
        tail = f" · {elapsed}{hint}"
        prefix = f"{frame} {info.command_id}  "
        cmd_budget = max(8, avail - cell_len(prefix) - cell_len(tail))
        cmd = clip_cells(one_line(info.command), cmd_budget)
        out.append(f"{frame} ", style=SNOW_COLORS["warning"])
        out.append(info.command_id, style=f"bold {SNOW_COLORS['warning']}")
        out.append("  ", style="")
        out.append(cmd, style=SNOW_COLORS["tool"])
        out.append(f" · {elapsed}", style=SNOW_COLORS["note"])
        if hint:
            out.append(hint, style=SNOW_COLORS["divider"])
    extra = len(running) - len(visible)
    if extra > 0:
        out.append(f"\n  … +{extra} more running · /bg", style=SNOW_COLORS["note"])
    return out


def format_bg_list(
    commands: Sequence[BackgroundCommandInfo], *, width: int = 78
) -> list[Text]:
    """Read-only ``/bg list`` rows for ``TranscriptWriter.post_result``."""
    if not commands:
        return [muted("No background commands in this session.")]
    rows: list[Text] = []
    for info in commands:
        icon, label, color_key = _status_badge(info)
        elapsed = (
            _elapsed_clock(info.elapsed_ms())
            if info.status == "running"
            else (format_duration(info.elapsed_ms(), always=True) or "0ms")
        )
        suffix = f" · {label} · {elapsed}"
        prefix = f"{icon} {info.command_id}  "
        cmd_budget = max(12, width - cell_len(prefix) - cell_len(suffix))
        cmd = clip_cells(one_line(info.command), cmd_budget)
        row = Text()
        row.append(f"{icon} ", style=SNOW_COLORS[color_key])
        row.append(info.command_id, style=f"bold {SNOW_COLORS['tool']}")
        row.append(f"  {cmd}", style="")
        row.append(SEPARATOR, style=SNOW_COLORS["divider"])
        row.append(label, style=SNOW_COLORS[color_key])
        row.append(SEPARATOR, style=SNOW_COLORS["divider"])
        row.append(elapsed, style=SNOW_COLORS["note"])
        rows.append(row)
    return rows


def format_bg_detail(info: BackgroundCommandInfo) -> list[Text]:
    """Detailed snapshot of one background command for ``/bg show`` or modal enter."""
    _icon, label, _color_key = _status_badge(info)
    duration = format_duration(info.elapsed_ms(), always=True) or "0ms"
    items = [
        ("Command ID", f"{info.command_id} (pid {info.pid})"),
        ("Status", f"{label} · {duration}"),
        ("Command", one_line(info.command)),
    ]
    if info.truncated:
        items.append(("Output", "truncated to buffer/envelope budget"))
    if info.note:
        items.append(("Note", info.note))
    rows = detail_rows(items)
    rows.extend(
        _output_preview_rows("stdout", info.stdout, SNOW_COLORS["tool"], _SHOW_OUTPUT_LINES)
    )
    rows.extend(
        _output_preview_rows("stderr", info.stderr, SNOW_COLORS["error"], _SHOW_OUTPUT_LINES)
    )
    if not info.stdout.strip() and not info.stderr.strip():
        rows.append(muted("(no output yet)" if info.status == "running" else "(no output)"))
    return rows


def _output_preview_rows(
    stream_name: str, text: str, style: str, max_lines: int
) -> list[Text]:
    if not text.strip():
        return []
    raw_lines = text.rstrip("\n").splitlines()
    rows = [Text(f"{stream_name} ({len(raw_lines)} lines):", style=SNOW_COLORS["note"])]
    omitted = max(0, len(raw_lines) - max_lines)
    if omitted:
        rows.append(Text(f"  … {omitted} earlier line(s) omitted …", style=SNOW_COLORS["warning"]))
    for line in raw_lines[-max_lines:]:
        rows.append(Text(f"  {clip_line_chars(line, 200)}", style=style))
    return rows


def _lead_with(text: Text, frame: str) -> None:
    """Replace the status icon a ``/bg`` row starts with, keeping its styles."""
    if text.plain:
        text.plain = frame + text.plain[1:]


def _render_modal_preview(
    info: BackgroundCommandInfo | None, width: int, height: int, *, frame: str | None = None
) -> Text:
    """Compact live output preview block rendered inside ``BackgroundProcessScreen``."""
    if info is None:
        return muted("No command selected.")
    icon, label, color_key = _status_badge(info, frame=frame)
    elapsed = (
        _elapsed_clock(info.elapsed_ms())
        if info.status == "running"
        else (format_duration(info.elapsed_ms(), always=True) or "0ms")
    )
    out = Text()
    out.append(f"{icon} {info.command_id}", style=f"bold {SNOW_COLORS[color_key]}")
    out.append(f" · pid {info.pid} · ", style=SNOW_COLORS["note"])
    out.append(label, style=SNOW_COLORS[color_key])
    out.append(f" · {elapsed}\n", style=SNOW_COLORS["note"])
    cmd_line = clip_cells(one_line(info.command), max(16, width - 6))
    out.append(f"$ {cmd_line}\n", style=SNOW_COLORS["tool"])

    lines: list[tuple[str, str]] = []
    if info.stdout.strip():
        for row in info.stdout.rstrip("\n").splitlines():
            lines.append((row, SNOW_COLORS["note"]))
    if info.stderr.strip():
        for row in info.stderr.rstrip("\n").splitlines():
            lines.append((row, SNOW_COLORS["error"]))
    if not lines:
        empty = "(no output yet)" if info.status == "running" else "(no output)"
        out.append(empty, style=SNOW_COLORS["note"])
        return out
    # Share the space below the controls and command metadata with the list.
    limit = min(_PREVIEW_TAIL_LINES, max(1, (height - 10) // 2))
    tail = lines[-limit:]
    skipped = len(lines) - len(tail)
    if skipped > 0 and height >= 16:
        out.append(f"… {skipped} earlier line(s)\n", style=SNOW_COLORS["divider"])
    for idx, (text, style) in enumerate(tail):
        if idx:
            out.append("\n")
        out.append(clip_cells(text.replace("\t", "    "), max(16, width - 6)), style=style)
    return out


class BackgroundProcessScreen(InlineCardScreen):
    """Interactive inline card for inspecting and stopping background commands.

    Dismisses with ``("inspect", command_id)`` on ``enter`` (so the host prints
    the full snapshot to the scrollback) or ``None`` on ``esc``. Pressing ``k``
    or ``x`` stops a highlighted running command directly in place.
    """

    CSS = (
        InlineCardScreen.CSS
        + """
    #bg-preview {
        height: auto;
        border-top: solid $border-blurred;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        background: transparent;
    }
    #bg-action-note {
        height: auto;
        color: $warning;
        display: none;
    }
    """
    )

    BINDINGS = [
        Binding("escape", "close_modal", "Close"),
        Binding("k", "stop_selected", "Stop", show=False),
        Binding("x", "stop_selected", "Stop", show=False),
    ]

    def __init__(
        self,
        source: Any,
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__(cancel_exit_window)
        self._source = source
        self._command_ids: list[str] = []
        self._timer: Any = None
        self._spin_timer: Any = None
        self._stopping_ids: set[str] = set()
        #: Options of the commands still running; the preview shows one of them.
        self._running_rows: list[int] = []
        self._preview_text: Text | None = None
        self._preview_running = False
        self._clock: Callable[[], float] = monotonic

    def _list_all(self, *, include_output: bool = False) -> tuple[BackgroundCommandInfo, ...]:
        fn = getattr(self._source, "all_background_commands", None) or self._source.all_commands
        return tuple(fn(include_output=include_output))

    def _get_one(
        self, command_id: str, *, include_output: bool = True
    ) -> BackgroundCommandInfo | None:
        fn = getattr(self._source, "get_background_command", None) or self._source.get_command
        return fn(command_id, include_output=include_output)

    def _stop_one(self, command_id: str) -> BackgroundCommandInfo | None:
        fn = getattr(self._source, "stop_background_command", None) or self._source.stop_command
        return fn(command_id, by_user=True)

    def compose(self) -> ComposeResult:
        status = Static("", id="bg-picker-status", classes="card-count", markup=False)
        with ListCard(id="bg-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Background commands", classes="card-title", markup=False)
                yield status
            yield PickerList(id="bg-picker-options", counter=status, noun="commands")
            yield Static("", id="bg-preview", markup=False)
            yield Static("", id="bg-action-note", markup=False)
            yield Static(
                "↑/↓ select · enter view output · k stop running · esc close",
                classes="card-hint",
                markup=False,
            )

    def on_mount(self) -> None:
        self._populate()
        self._timer = self.set_interval(_PREVIEW_TICK_SECONDS, self._refresh_live)
        self._spin_timer = self.set_interval(STATUS_TICK_SECONDS, self._spin)
        self.call_after_refresh(self.query_one("#bg-picker-options", PickerList).focus)

    def on_unmount(self) -> None:
        for timer in (self._timer, self._spin_timer):
            if timer is not None:
                timer.stop()
        self._timer = None
        self._spin_timer = None

    def _spinner_frame(self) -> str:
        elapsed = self._clock()
        return SPINNER_FRAMES[int(elapsed / STATUS_TICK_SECONDS) % len(SPINNER_FRAMES)]

    def _spin(self) -> None:
        """Turn the icon of every running row and of the preview header.

        Only the first cell changes: the list is not rebuilt and the output
        preview keeps its own slower refresh.
        """
        if not self._running_rows and not self._preview_running:
            return
        frame = self._spinner_frame()
        try:
            picker = self.query_one("#bg-picker-options", PickerList)
            preview = self.query_one("#bg-preview", Static)
        except NoMatches:
            return
        width = picker.scrollable_content_region.width or 80
        for index in self._running_rows:
            option = picker.get_option_at_index(index)
            if isinstance(option, PickerOption):
                _lead_with(option.label, frame)
                picker.replace_option_prompt_at_index(
                    index, option.row(width, highlighted=index == picker.highlighted)
                )
        if self._preview_running and self._preview_text is not None:
            _lead_with(self._preview_text, frame)
            preview.update(self._preview_text)

    def _selected_id(self) -> str | None:
        try:
            picker = self.query_one("#bg-picker-options", PickerList)
        except NoMatches:
            return None
        idx = picker.highlighted
        if idx is None or not (0 <= idx < len(self._command_ids)):
            return None
        return self._command_ids[idx]

    def _populate(self, *, keep_id: str | None = None) -> None:
        picker = self.query_one("#bg-picker-options", PickerList)
        commands = self._list_all(include_output=False)
        frame = self._spinner_frame()
        rows: list[tuple[BackgroundCommandInfo, str, str, str, str]] = []
        self._running_rows = []
        for index, info in enumerate(commands):
            icon, label, color_key = _status_badge(info, frame=frame)
            if info.status == "running":
                self._running_rows.append(index)
            if info.command_id in self._stopping_ids and info.status == "running":
                label = "stopping…"
            elapsed = (
                _elapsed_clock(info.elapsed_ms())
                if info.status == "running"
                else (format_duration(info.elapsed_ms(), always=True) or "0ms")
            )
            rows.append((info, icon, label, color_key, elapsed))
        label_width = max((cell_len(row[2]) for row in rows), default=0)
        elapsed_width = max((cell_len(row[4]) for row in rows), default=0)

        options: list[PickerOption] = []
        self._command_ids = []
        selected: int | None = None
        for index, (info, icon, label, color_key, elapsed) in enumerate(rows):
            title = Text()
            title.append(f"{icon} ", style=SNOW_COLORS[color_key])
            title.append(info.command_id, style=f"bold {SNOW_COLORS['tool']}")
            title.append(f"  {one_line(info.command)}", style="")
            options.append(
                PickerOption(
                    title,
                    id=info.command_id,
                    details=((label, label_width), (elapsed, elapsed_width)),
                    keep_details=True,
                )
            )
            self._command_ids.append(info.command_id)
            if keep_id is not None and info.command_id == keep_id:
                selected = index
        picker.set_rows(options, selected=selected, empty="no commands")
        self._update_preview()

    def _refresh_live(self) -> None:
        keep_id = self._selected_id()
        self._populate(keep_id=keep_id)

    def _update_preview(self) -> None:
        try:
            preview = self.query_one("#bg-preview", Static)
        except NoMatches:
            return
        cmd_id = self._selected_id()
        info = self._get_one(cmd_id, include_output=True) if cmd_id else None
        width = preview.size.width or max(16, self.app.size.width - 8)
        self._preview_running = info is not None and info.status == "running"
        self._preview_text = _render_modal_preview(
            info,
            width,
            self.app.size.height,
            frame=self._spinner_frame() if self._preview_running else None,
        )
        preview.update(self._preview_text)

    def on_resize(self) -> None:
        self._update_preview()

    def on_option_list_option_highlighted(self, _event: OptionList.OptionHighlighted) -> None:
        self._update_preview()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        cmd_id = event.option.id
        if cmd_id:
            self.dismiss(("inspect", cmd_id))

    def action_close_modal(self) -> None:
        self.dismiss(None)

    def action_stop_selected(self) -> None:
        cmd_id = self._selected_id()
        if not cmd_id:
            return
        info = self._get_one(cmd_id, include_output=False)
        if info is None or info.status != "running":
            self._set_note(f"{cmd_id} is not running.")
            return
        if cmd_id in self._stopping_ids:
            return
        self._stopping_ids.add(cmd_id)
        self._set_note(f"Stopping {cmd_id}…")
        self._populate(keep_id=cmd_id)

        def _stop_worker() -> None:
            self._stop_one(cmd_id)
            self.app.call_from_thread(self._on_stop_done, cmd_id)

        self.run_worker(_stop_worker, thread=True, group=f"bg-stop-{cmd_id}")

    def _on_stop_done(self, cmd_id: str) -> None:
        self._stopping_ids.discard(cmd_id)
        self._set_note(f"Stopped {cmd_id}.")
        self._populate(keep_id=cmd_id)

    def _set_note(self, text: str) -> None:
        try:
            note = self.query_one("#bg-action-note", Static)
        except NoMatches:
            return
        note.update(text)
        note.display = bool(text)


# ---- /bg slash command dispatch ---------------------------------------------


def run_bg_command(app: Any, argument: str) -> None:
    """Dispatch ``/bg [list|show ID|stop ID|stop all]`` against the chat app."""
    writer = app._writer
    chat = app._chat
    if not chat.has_background_support:
        writer.post_line("Background commands are unavailable in this session.", "note")
        return
    parts = argument.strip().split()
    if not parts:
        commands = chat.all_background_commands(include_output=False)
        if not commands:
            writer.post_line("No background commands in this session.", "note")
            return

        def _on_modal_result(result: Any) -> None:
            app._input.focus()
            if isinstance(result, tuple) and len(result) == 2 and result[0] == "inspect":
                info = chat.get_background_command(str(result[1]), include_output=True)
                if info is not None:
                    writer.post_result(f"Background {info.command_id}", format_bg_detail(info))

        app.push_screen(
            BackgroundProcessScreen(chat, app.cancel_exit_window),
            _on_modal_result,
        )
        return

    sub = parts[0].lower()
    if sub == "list":
        commands = chat.all_background_commands(include_output=False)
        running = sum(1 for item in commands if item.status == "running")
        title = (
            f"Background commands · {running} running"
            if running
            else f"Background commands · {len(commands)}"
        )
        writer.post_result(
            title,
            format_bg_list(commands, width=max(40, writer.row_width - 2)),
        )
        return

    if sub == "show":
        if len(parts) < 2:
            writer.post_line("/bg show: specify a command id, e.g. /bg show bg-1.", "error")
            return
        info = chat.get_background_command(parts[1], include_output=True)
        if info is None:
            writer.post_line(f"/bg show: no background command {parts[1]!r}.", "error")
            return
        writer.post_result(f"Background {info.command_id}", format_bg_detail(info))
        return

    if sub in ("stop", "kill"):
        if len(parts) < 2:
            writer.post_line(
                "/bg stop: specify a command id or 'all', e.g. /bg stop bg-1.",
                "error",
            )
            return
        target = parts[1]
        if target.lower() == "all":
            stopped = chat.stop_all_background_commands(by_user=True)
            if not stopped:
                writer.post_line("No running background commands to stop.", "note")
                return
            writer.post_line(f"Stopped {stopped} background command(s).", "note")
            return
        info = chat.get_background_command(target, include_output=False)
        if info is None:
            writer.post_line(f"/bg stop: no background command {target!r}.", "error")
            return
        if info.status != "running":
            writer.post_line(f"/bg stop: {target} is already {info.status}.", "note")
            return
        chat.stop_background_command(target, by_user=True)
        writer.post_line(f"Stopped background command {target}.", "note")
        return

    # Convenience shorthand: ``/bg bg-1`` acts like ``/bg show bg-1``.
    info = chat.get_background_command(parts[0], include_output=True)
    if info is not None:
        writer.post_result(f"Background {info.command_id}", format_bg_detail(info))
        return
    writer.post_line(
        f"/bg: unknown subcommand {parts[0]!r}; use /bg, /bg list, /bg show ID or /bg stop ID.",
        "error",
    )


def refresh_bg_strip(
    widget: Any,
    chat: Any,
    *,
    width: int,
    since: float | None,
    tick_seconds: float,
    frames: str,
) -> None:
    """Update the live ``#bg-view`` widget from ``chat``'s running subagents and commands."""
    from time import monotonic

    subagents = tuple(getattr(chat, "running_subagents", ()) or ())
    running = chat.running_background_commands(include_output=False)
    if not subagents and not running:
        if widget.display:
            widget.update("")
            widget.display = False
        return
    elapsed = monotonic() - (since if since is not None else monotonic())
    frame_index = int(elapsed / tick_seconds) % len(frames)
    frame = frames[frame_index]
    sections: list[Text] = []
    if subagents:
        sub_text = format_subagent_strip(
            subagents, width=max(20, width), frame_index=frame_index, frames=frames
        )
        if sub_text is not None:
            sections.append(sub_text)
    if running:
        bg_text = format_bg_strip(running, width=max(20, width), frame=frame)
        if bg_text is not None:
            sections.append(bg_text)
    if not sections:
        if widget.display:
            widget.update("")
            widget.display = False
        return
    widget.update(Text("\n").join(sections))
    widget.display = True


def post_orphaned_bg_note(session: Any, writer: Any) -> None:
    """Post a subtle note if a resumed session had orphaned background commands."""
    orphaned = getattr(session, "orphaned_background", ())
    if orphaned:
        ids = ", ".join(cid for cid, _ in orphaned)
        writer.post_line(
            f"Previous background command(s) ({ids}) no longer exist after restart.",
            "note",
        )


__all__ = [
    "BackgroundProcessScreen",
    "format_bg_detail",
    "format_bg_list",
    "format_bg_strip",
    "format_subagent_strip",
    "post_orphaned_bg_note",
    "refresh_bg_strip",
    "run_bg_command",
]
