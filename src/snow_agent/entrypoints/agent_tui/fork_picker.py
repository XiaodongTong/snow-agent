"""Full-viewport ``/fork`` turn picker with live preview and expanded inspection."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from .inline_card import inline_input_css
from .palette import SNOW_COLORS
from .presentation import SEPARATOR, fitted_row, heading, muted
from .tool_detail import clip_cells, one_line, plural

if TYPE_CHECKING:
    from ...core.agent_runtime import ForkTurnItem

#: Terminal height threshold below which the compact preview shrinks to 2 lines.
_SHORT_TERMINAL_HEIGHT = 16
#: Width of the aligned ``You:   `` / ``Agent: `` preview label column.
_PREVIEW_LABEL_WIDTH = 7


def _local_hhmm(value: Any) -> str:
    """Local ``HH:MM`` for a stored UTC ISO timestamp; empty string when absent."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%H:%M")


def _short_model_name(model_id: Any) -> str:
    """Model identifier without its provider namespace."""
    text = str(model_id or "").strip()
    return text.rsplit("/", 1)[-1] if text else ""


def _file_paths(files: Sequence[Any]) -> tuple[str, ...]:
    """Extract normalized path strings from turn file records."""
    paths: list[str] = []
    for item in files or ():
        path = str(item.get("path") or "") if isinstance(item, dict) else str(item or "")
        if path:
            paths.append(path)
    return tuple(paths)


def _format_file_entry(item: Any) -> str:
    """Format one changed file entry for the expanded turn preview."""
    if isinstance(item, dict):
        path = str(item.get("path") or "")
        change = str(item.get("change") or "").strip()
        if path and change:
            return f"{path} ({change})"
        return path
    return str(item or "")


def _preview_content_lines(height: int) -> int:
    """Number of content lines allocated to the compact bottom preview pane."""
    if height < _SHORT_TERMINAL_HEIGHT:
        return 2
    if height < 22:
        return 6
    if height < 28:
        return 7
    return 8


def _wrap_cells(text: str, max_cells: int, max_lines: int) -> list[str]:
    """Wrap ``text`` into at most ``max_lines`` lines bounded by ``max_cells``."""
    width = max(4, max_cells)
    limit = max(1, max_lines)
    raw_paragraphs = [
        line.replace("\t", "    ").strip()
        for line in (text or "").splitlines()
        if line.strip()
    ]
    if not raw_paragraphs:
        return ["(empty)"]

    wrapped: list[str] = []
    truncated = False
    for p_idx, paragraph in enumerate(raw_paragraphs):
        remaining = paragraph
        while remaining:
            if len(wrapped) == limit:
                truncated = True
                break
            if cell_len(remaining) <= width:
                wrapped.append(remaining)
                remaining = ""
                break
            # Take the longest prefix that fits within ``width`` terminal cells.
            used = 0
            split_at = 0
            last_space = -1
            for idx, char in enumerate(remaining):
                w = max(1, cell_len(char))
                if used + w > width:
                    break
                used += w
                split_at = idx + 1
                if char == " ":
                    last_space = idx
            if split_at == 0:
                split_at = 1
            if len(wrapped) == limit - 1:
                # Last allowed line: clip the rest cleanly with an ellipsis.
                wrapped.append(clip_cells(remaining, width))
                return wrapped
            if last_space > 0 and last_space >= split_at // 2:
                chunk = remaining[:last_space].rstrip()
                remaining = remaining[last_space + 1 :].lstrip()
            else:
                chunk = remaining[:split_at].rstrip()
                remaining = remaining[split_at:].lstrip()
            wrapped.append(chunk)
        if truncated:
            break
        if p_idx < len(raw_paragraphs) - 1 and len(wrapped) == limit:
            truncated = True
            break

    if truncated and wrapped:
        last = wrapped[-1]
        if not last.endswith("…"):
            wrapped[-1] = clip_cells(last + " …", width)
    return wrapped or ["(empty)"]


def format_fork_status(selected_turn_no: int | None, total_turns: int) -> str:
    """Right-aligned header status describing which turns the fork keeps."""
    if total_turns <= 0:
        return "0 turns"
    if selected_turn_no is None:
        return f"0/{total_turns} matching"
    if selected_turn_no < total_turns:
        dropped = total_turns - selected_turn_no
        return (
            f"{selected_turn_no}/{total_turns} · "
            f"keeps turns 1–{selected_turn_no} (drops {dropped})"
        )
    noun = "turn" if total_turns == 1 else "turns"
    return f"{total_turns}/{total_turns} · copies all {total_turns} {noun}"


def format_fork_meta(turn: Any) -> Text:
    """Meta summary line for the preview panes: ``Turn #K · HH:MM · model · tools · files``."""
    out = Text()
    out.append(f"Turn #{turn.turn_no}", style=f"bold {SNOW_COLORS['accent']}")
    parts: list[str] = []
    hhmm = _local_hhmm(getattr(turn, "created_at", ""))
    if hhmm:
        parts.append(hhmm)
    model = _short_model_name(getattr(turn, "model_id", ""))
    if model:
        parts.append(model)
    tool_count = int(getattr(turn, "tool_call_count", 0) or 0)
    if tool_count > 0:
        parts.append(plural(tool_count, "tool"))
    file_count = len(_file_paths(getattr(turn, "files", ())))
    if file_count > 0:
        parts.append(plural(file_count, "file"))
    for part in parts:
        out.append(SEPARATOR, style=SNOW_COLORS["divider"])
        out.append(part, style=SNOW_COLORS["note"])
    return out


def filter_fork_turns(turns: Sequence[Any], query: str) -> list[Any]:
    """Filter chronological turns by prompt, reply, changed files, or ``#number``."""
    needle = query.strip().casefold()
    if not needle:
        return list(turns)
    matched: list[Any] = []
    for turn in turns:
        turn_tag = f"#{turn.turn_no}"
        if (
            needle in turn_tag
            or needle in str(getattr(turn, "user_preview", "") or "").casefold()
            or needle in str(getattr(turn, "user_text", "") or "").casefold()
            or needle in str(getattr(turn, "reply_preview", "") or "").casefold()
            or needle in str(getattr(turn, "reply_text", "") or "").casefold()
            or any(
                needle in path.casefold()
                for path in _file_paths(getattr(turn, "files", ()))
            )
        ):
            matched.append(turn)
    return matched


def format_fork_row(
    turn: Any,
    *,
    cutoff: int,
    width: int,
    num_width: int = 2,
    tool_col_width: int = 0,
) -> Text:
    """Format one turn row with cutoff state (included / cutoff / excluded)."""
    turn_no = int(turn.turn_no)
    dim_style = f"dim {SNOW_COLORS['note']}"
    excluded = turn_no > cutoff
    selected = turn_no == cutoff

    if selected:
        prefix = heading("❯ ✂ ")
    elif excluded:
        prefix = Text("    ")
    else:
        prefix = Text("  ")
        prefix.append("│ ", style=SNOW_COLORS["accent_soft"])

    hhmm = _local_hhmm(getattr(turn, "created_at", "")) or "--:--"
    tool_count = int(getattr(turn, "tool_call_count", 0) or 0)
    tool_label = plural(tool_count, "tool") if tool_count > 0 else ""

    details_list: list[tuple[str | Text, int]] = [
        (Text(hhmm, style=dim_style) if excluded else hhmm, 5),
    ]
    if tool_col_width > 0:
        details_list.append(
            (Text(tool_label, style=dim_style) if excluded else tool_label, tool_col_width)
        )
    details = tuple(details_list)

    avail = max(8, width - prefix.cell_len)
    details_width = sum(size + 2 for _, size in details)
    left_budget = avail - details_width if avail - details_width >= 10 else avail

    num_label = f"#{turn_no}".ljust(max(2, num_width))
    user_raw = one_line(
        str(getattr(turn, "user_preview", "") or getattr(turn, "user_text", "") or "")
    )
    reply_raw = one_line(
        str(getattr(turn, "reply_preview", "") or getattr(turn, "reply_text", "") or "")
    )

    content_budget = max(4, left_budget - cell_len(num_label) - 2)
    user_shown = ""
    reply_shown = ""
    if not reply_raw:
        user_shown = clip_cells(user_raw, content_budget)
    elif cell_len(user_raw) + 4 + cell_len(reply_raw) <= content_budget:
        user_shown = user_raw
        reply_shown = reply_raw
    elif content_budget >= 18:
        reply_min = min(cell_len(reply_raw), max(8, content_budget // 3))
        user_cap = max(8, content_budget - 4 - reply_min)
        user_shown = clip_cells(user_raw, user_cap)
        reply_budget = content_budget - cell_len(user_shown) - 4
        if reply_budget >= 4:
            reply_shown = clip_cells(reply_raw, reply_budget)
    else:
        user_shown = clip_cells(user_raw, content_budget)

    title = Text()
    if excluded:
        title.append(num_label, style=dim_style)
        title.append("  ", style=dim_style)
        title.append(user_shown, style=dim_style)
        if reply_shown:
            title.append(f"  ↳ {reply_shown}", style=dim_style)
    elif selected:
        title.append(num_label, style=f"bold {SNOW_COLORS['accent']}")
        title.append("  ")
        title.append(user_shown, style="bold")
        if reply_shown:
            title.append("  ↳ ", style=SNOW_COLORS["accent_soft"])
            title.append(reply_shown, style=f"bold {SNOW_COLORS['note']}")
    else:
        title.append(num_label, style=SNOW_COLORS["secondary"])
        title.append("  ")
        title.append(user_shown)
        if reply_shown:
            title.append("  ↳ ", style=SNOW_COLORS["divider"])
            title.append(reply_shown, style=SNOW_COLORS["note"])

    row = prefix
    row.append_text(fitted_row(title, details, avail))
    return row


def format_fork_preview(turn: Any | None, *, width: int, height: int) -> Text:
    """Render the compact bottom preview pane for the highlighted turn."""
    budget = _preview_content_lines(height)
    if turn is None:
        return muted("No turn selected.")

    content_width = max(8, width - _PREVIEW_LABEL_WIDTH)
    user_body = str(getattr(turn, "user_text", "") or getattr(turn, "user_preview", "") or "")
    reply_body = str(getattr(turn, "reply_text", "") or getattr(turn, "reply_preview", "") or "")

    if height < _SHORT_TERMINAL_HEIGHT:
        you_line = clip_cells(one_line(user_body) or "(empty)", content_width)
        agent_line = clip_cells(one_line(reply_body) or "(empty)", content_width)
        out = Text()
        out.append("You:   ", style=f"bold {SNOW_COLORS['accent']}")
        out.append(you_line, style=SNOW_COLORS["note"] if you_line == "(empty)" else "")
        out.append("\n")
        out.append("Agent: ", style=f"bold {SNOW_COLORS['secondary']}")
        out.append(agent_line, style=SNOW_COLORS["note"] if agent_line == "(empty)" else "")
        return out

    you_lines = _wrap_cells(user_body, content_width, max_lines=2)
    agent_budget = max(1, budget - 1 - len(you_lines))
    agent_lines = _wrap_cells(reply_body, content_width, max_lines=agent_budget)

    rows: list[Text] = [format_fork_meta(turn)]
    for idx, line in enumerate(you_lines):
        row = Text()
        if idx == 0:
            row.append("You:   ", style=f"bold {SNOW_COLORS['accent']}")
        else:
            row.append(" " * _PREVIEW_LABEL_WIDTH)
        row.append(line, style=SNOW_COLORS["note"] if line == "(empty)" else "")
        rows.append(row)
    for idx, line in enumerate(agent_lines):
        row = Text()
        if idx == 0:
            row.append("Agent: ", style=f"bold {SNOW_COLORS['secondary']}")
        else:
            row.append(" " * _PREVIEW_LABEL_WIDTH)
        row.append(line, style=SNOW_COLORS["note"] if line == "(empty)" else "")
        rows.append(row)
    return Text("\n").join(rows)


def format_fork_expanded(turn: Any) -> Text:
    """Render the full scrollable inspection view for Turn ``#K``."""
    user_body = str(
        getattr(turn, "user_text", "") or getattr(turn, "user_preview", "") or ""
    ).strip()
    reply_body = str(
        getattr(turn, "reply_text", "") or getattr(turn, "reply_preview", "") or ""
    ).strip()
    files = getattr(turn, "files", ()) or ()

    out = format_fork_meta(turn)
    out.append("\n\n")
    out.append("You:\n", style=f"bold {SNOW_COLORS['accent']}")
    if user_body:
        out.append(user_body)
    else:
        out.append("(empty)", style=SNOW_COLORS["note"])
    out.append("\n\n")
    out.append("Agent:\n", style=f"bold {SNOW_COLORS['secondary']}")
    if reply_body:
        out.append(reply_body)
    else:
        out.append("(empty)", style=SNOW_COLORS["note"])
    file_entries = [entry for entry in (_format_file_entry(f) for f in files) if entry]
    if file_entries:
        out.append(
            f"\n\nFiles changed ({len(file_entries)}):\n",
            style=f"bold {SNOW_COLORS['success']}",
        )
        for idx, entry in enumerate(file_entries):
            if idx:
                out.append("\n")
            out.append(f"  • {entry}", style=SNOW_COLORS["note"])
    return out


def format_fork_hint(
    selected_turn_no: int | None,
    *,
    expanded: bool,
    filtering: bool,
    running_bg_count: int = 0,
) -> Text:
    """Format the 1-row footer hint for list or expanded preview mode."""
    if expanded and selected_turn_no is not None:
        base = f"↑/↓ scroll · space/esc back · enter fork turns 1–{selected_turn_no}"
    elif selected_turn_no is not None:
        expand_key = "tab" if filtering else "space"
        base = (
            f"↑/↓ select · {expand_key} expand · "
            f"enter fork turns 1–{selected_turn_no} · esc cancel"
        )
    else:
        base = "↑/↓ select · esc cancel"
    hint = Text(base, style=SNOW_COLORS["note"])
    if running_bg_count > 0:
        noun = "cmd" if running_bg_count == 1 else "cmds"
        hint.append(
            f" · {running_bg_count} bg {noun} will stop",
            style=SNOW_COLORS["warning"],
        )
    return hint


class _ForkFilterInput(Input):
    """Filter input that toggles expanded preview on ``space`` when empty."""

    def on_key(self, event: events.Key) -> None:
        if event.key == "space" and not self.value:
            event.stop()
            event.prevent_default()
            if isinstance(self.screen, ForkPickerScreen):
                self.screen.action_toggle_expand()


class ForkPickerScreen(ModalScreen[int | None]):
    """Interactive full-viewport turn picker for ``/fork``."""

    CSS = """
    ForkPickerScreen {
        height: 100vh;
        background: ansi_default;
        overflow: hidden;
    }
    #fork-picker {
        width: 100%;
        height: 100%;
        padding: 0 1;
    }
    #fork-picker-header {
        height: 1;
    }
    #fork-picker-title {
        width: 1fr;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #fork-picker-status {
        width: auto;
        color: $text-muted;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #fork-picker-options {
        height: 1fr;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #fork-picker-preview {
        height: auto;
        border-top: solid $border-blurred;
        background: transparent;
    }
    #fork-picker-expanded {
        height: 1fr;
        background: transparent;
        border-top: solid $border-blurred;
        scrollbar-size: 1 1;
        display: none;
    }
    #fork-picker-expanded-body {
        height: auto;
        width: 100%;
    }
    #fork-picker-hint {
        height: 1;
        color: $text-muted;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    """ + inline_input_css("#fork-picker-search")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("ctrl+c", "cancel", "Cancel", priority=True),
        Binding("up", "move(-1)", "Previous turn", priority=True),
        Binding("down", "move(1)", "Next turn", priority=True),
        Binding("pageup", "page(-1)", "Page up", priority=True),
        Binding("pagedown", "page(1)", "Page down", priority=True),
        Binding("tab", "toggle_expand", "Expand preview", priority=True),
        Binding("space", "space_toggle", "Expand preview"),
        Binding("enter", "confirm", "Fork"),
    ]

    def __init__(
        self,
        turns: Sequence[ForkTurnItem | Any],
        current_session_id: str | None,
        cancel_exit_window: Callable[[], None],
        *,
        running_bg_count: int = 0,
    ) -> None:
        super().__init__()
        self._turns: list[Any] = list(turns)
        self._matches: list[Any] = list(turns)
        self._session_id = current_session_id or ""
        self._cancel_exit_window = cancel_exit_window
        self._running_bg_count = max(0, int(running_bg_count))
        self._selected = max(0, len(self._matches) - 1)
        self._scroll_top = 0
        self._expanded = False
        self._filter_value = ""
        self._num_width = max(
            (len(f"#{int(turn.turn_no)}") for turn in self._turns),
            default=2,
        )
        self._tool_col_width = max(
            (
                cell_len(plural(int(turn.tool_call_count), "tool"))
                for turn in self._turns
                if int(getattr(turn, "tool_call_count", 0) or 0) > 0
            ),
            default=0,
        )

    def compose(self) -> ComposeResult:
        title = heading("Fork session")
        short_id = self._session_id[:10]
        if short_id:
            title.append(f" · {short_id}", style=SNOW_COLORS["note"])
        with Vertical(id="fork-picker"):
            with Horizontal(id="fork-picker-header"):
                yield Static(title, id="fork-picker-title", markup=False)
                yield Static("", id="fork-picker-status", markup=False)
            search = _ForkFilterInput(
                placeholder="Filter turns by prompt, reply, file or #number…",
                id="fork-picker-search",
            )
            search.cursor_blink = False
            yield search
            yield Static("", id="fork-picker-options", markup=False)
            yield Static("", id="fork-picker-preview", markup=False)
            with VerticalScroll(id="fork-picker-expanded"):
                yield Static("", id="fork-picker-expanded-body", markup=False)
            yield Static("", id="fork-picker-hint", markup=False)

    def on_mount(self) -> None:
        self._render_all()
        self.call_after_refresh(self._focus_search)

    def _focus_search(self) -> None:
        if not self.is_mounted or self._expanded:
            return
        try:
            self.query_one("#fork-picker-search", Input).focus()
        except NoMatches:
            pass

    def on_mouse_down(self) -> None:
        self._cancel_exit_window()

    def on_resize(self, _event: events.Resize) -> None:
        if self.is_mounted:
            self._render_all()

    @property
    def _selected_turn(self) -> Any | None:
        if 0 <= self._selected < len(self._matches):
            return self._matches[self._selected]
        return None

    @property
    def _list_rows(self) -> int:
        height = self.app.size.height
        preview_rows = _preview_content_lines(height) + 1  # +1 for top border
        # Reserve header (1), filter input (2), preview pane, and footer hint (1).
        return max(1, height - 4 - preview_rows)

    def _sync_scroll(self, visible_rows: int) -> None:
        total = len(self._matches)
        if total <= visible_rows:
            self._scroll_top = 0
            return
        max_top = total - visible_rows
        if self._selected < self._scroll_top:
            self._scroll_top = self._selected
        elif self._selected >= self._scroll_top + visible_rows:
            self._scroll_top = self._selected - visible_rows + 1
        self._scroll_top = max(0, min(self._scroll_top, max_top))

    def _render_all(self) -> None:
        if not self.is_mounted:
            return
        width = max(20, self.app.size.width - 2)
        height = self.app.size.height
        selected = self._selected_turn
        selected_no = int(selected.turn_no) if selected is not None else None

        status = self.query_one("#fork-picker-status", Static)
        status.update(format_fork_status(selected_no, len(self._turns)))

        hint = self.query_one("#fork-picker-hint", Static)
        hint.update(
            format_fork_hint(
                selected_no,
                expanded=self._expanded,
                filtering=bool(self._filter_value),
                running_bg_count=self._running_bg_count,
            )
        )

        search = self.query_one("#fork-picker-search", Input)
        options = self.query_one("#fork-picker-options", Static)
        preview = self.query_one("#fork-picker-preview", Static)
        expanded_view = self.query_one("#fork-picker-expanded", VerticalScroll)

        if self._expanded and selected is not None:
            search.display = False
            options.display = False
            preview.display = False
            expanded_view.display = True
            self.query_one("#fork-picker-expanded-body", Static).update(
                format_fork_expanded(selected)
            )
            return

        self._expanded = False
        search.display = True
        options.display = True
        preview.display = True
        expanded_view.display = False

        preview_lines = _preview_content_lines(height)
        preview.styles.height = preview_lines + 1

        if not self._matches:
            options.update(muted("No matching turns"))
            preview.update(format_fork_preview(None, width=width, height=height))
            return

        visible_rows = self._list_rows
        self._sync_scroll(visible_rows)
        cutoff = int(selected.turn_no) if selected is not None else 0
        slice_end = self._scroll_top + visible_rows
        rows = [
            format_fork_row(
                turn,
                cutoff=cutoff,
                width=width,
                num_width=self._num_width,
                tool_col_width=self._tool_col_width,
            )
            for turn in self._matches[self._scroll_top : slice_end]
        ]
        options.update(Text("\n").join(rows))
        preview.update(format_fork_preview(selected, width=width, height=height))

    def on_input_changed(self, event: Input.Changed) -> None:
        self._cancel_exit_window()
        prev_turn_no = (
            int(self._selected_turn.turn_no) if self._selected_turn is not None else None
        )
        self._filter_value = event.value
        self._matches = filter_fork_turns(self._turns, event.value)
        if not self._matches:
            self._selected = 0
        else:
            kept = next(
                (
                    idx
                    for idx, item in enumerate(self._matches)
                    if prev_turn_no is not None and int(item.turn_no) == prev_turn_no
                ),
                None,
            )
            self._selected = kept if kept is not None else len(self._matches) - 1
        self._render_all()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_confirm()

    def action_move(self, direction: int) -> None:
        self._cancel_exit_window()
        if self._expanded:
            expanded = self.query_one("#fork-picker-expanded", VerticalScroll)
            if direction < 0:
                expanded.scroll_up(animate=False)
            else:
                expanded.scroll_down(animate=False)
            return
        if self._matches:
            self._selected = max(0, min(self._selected + direction, len(self._matches) - 1))
            self._render_all()

    def action_page(self, direction: int) -> None:
        self._cancel_exit_window()
        if self._expanded:
            expanded = self.query_one("#fork-picker-expanded", VerticalScroll)
            if direction < 0:
                expanded.scroll_page_up(animate=False)
            else:
                expanded.scroll_page_down(animate=False)
            return
        if not self._matches:
            return
        step = max(1, self._list_rows - 1)
        self._selected = max(0, min(self._selected + direction * step, len(self._matches) - 1))
        self._render_all()

    def action_toggle_expand(self) -> None:
        self._cancel_exit_window()
        if self._expanded:
            self._expanded = False
            self._render_all()
            self.call_after_refresh(self._focus_search)
            return
        if self._selected_turn is None:
            return
        self._expanded = True
        self._render_all()
        expanded = self.query_one("#fork-picker-expanded", VerticalScroll)
        expanded.scroll_home(animate=False)
        expanded.focus()

    def action_space_toggle(self) -> None:
        if not self._expanded and isinstance(self.focused, Input) and self.focused.value:
            return
        self.action_toggle_expand()

    def action_confirm(self) -> None:
        self._cancel_exit_window()
        selected = self._selected_turn
        if selected is not None:
            self.dismiss(int(selected.turn_no))

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        if self._expanded:
            self._expanded = False
            self._render_all()
            self.call_after_refresh(self._focus_search)
            return
        self.dismiss(None)


__all__ = [
    "ForkPickerScreen",
    "filter_fork_turns",
    "format_fork_expanded",
    "format_fork_hint",
    "format_fork_meta",
    "format_fork_preview",
    "format_fork_row",
    "format_fork_status",
]
