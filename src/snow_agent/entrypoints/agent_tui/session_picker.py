"""Full-viewport session picker and append-only ``/sessions`` listing formatter."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from .inline_card import InlineCardScreen
from .palette import SNOW_COLORS
from .presentation import fitted_row, heading, muted
from .status import SPINNER_FRAMES, STATUS_TICK_SECONDS

#: Recent sessions shown by the append-only ``/sessions`` command.
SESSIONS_LISTING_LIMIT = 10
_PICKER_HINT = "←/→ page · ↑/↓ select · enter resume · esc cancel"


def _local_hhmm(value: Any) -> str:
    """Local ``MM-DD HH:MM`` for a stored UTC timestamp; ``--`` when absent."""
    if not isinstance(value, str) or not value:
        return "--"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return "--"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%m-%d %H:%M")


def _session_columns(
    session: dict[str, Any], *, spinner_frame: str | None = None
) -> tuple[tuple[str | Text, int], ...]:
    live = session.get("live")
    if live == "running" and spinner_frame is not None:
        status: str | Text = Text(spinner_frame, style=SNOW_COLORS["secondary"])
    else:
        status = live or ("In use" if session.get("active") else "")
    return (
        (_local_hhmm(session.get("updated_at")), 11),
        (f"{session.get('turn_count', 0)}t", 4),
        (status, 10),
    )


def _session_title(session: dict[str, Any], current_id: str | None) -> Text:
    current = current_id is not None and session.get("session_id") == current_id
    title = heading("● ") if current else Text("  ")
    title.append(" ".join(str(session.get("title") or "(untitled)").split()))
    return title


def format_sessions_listing(
    sessions: list[dict[str, Any]],
    current_id: str | None = None,
    *,
    show_cwd: bool = False,
    width: int,
) -> list[Text]:
    """Style the saved session rows the same way as the resume picker."""
    rows = []
    for session in sessions:
        title = _session_title(session, current_id)
        short_id = (str(session.get("session_id", ""))[:10], 10)
        rows.append(fitted_row(title, (short_id, *_session_columns(session)), width))
        if show_cwd:
            rows.append(muted(f"  Workspace · {session.get('cwd')}"))
    if not rows:
        return [muted("No saved agent sessions yet.")]
    rows.append(muted("Use /resume to select a session or agent sessions list for full IDs."))
    return rows


class SessionPickerScreen(ModalScreen[str | None]):
    """Browse a workspace's saved sessions in the terminal's live viewport."""

    CSS = """
    SessionPickerScreen {
        height: 100vh;
        background: ansi_default;
        overflow: hidden;
    }
    #session-picker {
        width: 100%;
        height: 100%;
        padding: 0 1;
    }
    #session-picker-header {
        height: 1;
    }
    #session-picker-title {
        width: 1fr;
        color: $accent;
        text-style: bold;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #session-picker-status {
        width: auto;
        color: $text-muted;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #session-picker-search {
        border: none;
        background: transparent;
        padding: 0;
        height: 1;
    }
    #session-picker-options {
        height: 1fr;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #session-picker-hint {
        height: 1;
        color: $text-muted;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("left,pageup", "page(-1)", "Previous page", priority=True),
        Binding("right,pagedown", "page(1)", "Next page", priority=True),
        Binding("up", "move(-1)", "Previous session", priority=True),
        Binding("down", "move(1)", "Next session", priority=True),
    ]

    def __init__(
        self,
        sessions: list[dict[str, Any]],
        current_id: str | None,
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__()
        self._sessions = sessions
        self._matches = sessions
        self._current_id = current_id
        self._cancel_exit_window = cancel_exit_window
        self._selected = 0
        self._frame = 0
        self._spinner_timer: Any = None
        self._has_running = any(session.get("live") == "running" for session in sessions)

    def compose(self) -> ComposeResult:
        with Vertical(id="session-picker"):
            with Horizontal(id="session-picker-header"):
                yield Static("Resume session", id="session-picker-title", markup=False)
                yield Static("", id="session-picker-status", markup=False)
            search = Input(
                placeholder="Filter by title, summary or model…",
                id="session-picker-search",
            )
            search.cursor_blink = False
            yield search
            yield Static("", id="session-picker-options", markup=False)
            yield Static(_PICKER_HINT, id="session-picker-hint", markup=False)

    def on_mount(self) -> None:
        self._render_page()
        if self._has_running:
            self._spinner_timer = self.set_interval(STATUS_TICK_SECONDS, self._spin)
        self.call_after_refresh(self.query_one("#session-picker-search", Input).focus)

    def on_unmount(self) -> None:
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None

    def _spin(self) -> None:
        if not self.is_mounted:
            return
        self._frame += 1
        if not self._matches:
            return
        size = self._page_size
        start = (self._selected // size) * size
        if any(
            session.get("live") == "running"
            for session in self._matches[start : start + size]
        ):
            self._render_page()

    def on_resize(self, event: events.Resize) -> None:
        if self.is_mounted:
            self._render_page()

    @property
    def _page_size(self) -> int:
        # Header, filter and footer each occupy one viewport row.
        return max(1, self.app.size.height - 3)

    def _render_page(self) -> None:
        options = self.query_one("#session-picker-options", Static)
        status = self.query_one("#session-picker-status", Static)
        total = len(self._matches)
        if not total:
            options.update(muted("No matching sessions"))
            status.update("0 sessions")
            return

        size = self._page_size
        page = self._selected // size
        page_count = (total - 1) // size + 1
        start = page * size
        width = self.app.size.width - 2  # one column of padding on each side
        frame = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        rows = []
        for index, session in enumerate(self._matches[start : start + size], start):
            title = _session_title(session, self._current_id)
            selected = index == self._selected
            marker = heading("❯ ") if selected else Text("  ")
            if selected:
                title.stylize("bold")
            marker.append_text(
                fitted_row(
                    title,
                    _session_columns(session, spinner_frame=frame),
                    width - marker.cell_len,
                )
            )
            rows.append(marker)
        options.update(Text("\n").join(rows))
        status.update(f"{self._selected + 1}/{total} · page {page + 1}/{page_count}")

    def on_input_changed(self, event: Input.Changed) -> None:
        self._cancel_exit_window()
        needle = event.value.strip().casefold()
        self._matches = self._sessions
        if needle:
            self._matches = [
                session for session in self._sessions
                if any(
                    needle in str(session.get(field) or "").casefold()
                    for field in ("title", "summary", "model_id")
                )
            ]
        self._selected = 0
        self._render_page()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._cancel_exit_window()
        if self._matches:
            self.dismiss(self._matches[self._selected]["session_id"])

    def action_move(self, direction: int) -> None:
        self._cancel_exit_window()
        if self._matches:
            self._selected = max(0, min(self._selected + direction, len(self._matches) - 1))
            self._render_page()

    def action_page(self, direction: int) -> None:
        self._cancel_exit_window()
        size = self._page_size
        page, row = divmod(self._selected, size)
        start = (page + direction) * size
        if not 0 <= start < len(self._matches):
            return
        self._selected = min(start + row, len(self._matches) - 1)
        self._render_page()

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class BuddyForkScreen(InlineCardScreen):
    """The transcript has scrolled into view. Only the fork decision accepts keys."""

    BINDINGS = [
        Binding("enter", "fork", "Create independent chat"),
        Binding("escape", "cancel", "Back"),
    ]

    def __init__(self, name: str, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(cancel_exit_window)
        self._buddy_name = name

    def compose(self) -> ComposeResult:
        with Vertical(id="buddy-fork", classes="inline-card"):
            yield Static(
                f"✦ {self._buddy_name} · Read-only Buddy history",
                classes="card-title", markup=False,
            )
            yield Static(
                "Copy the main chat and Buddy history into a new chat? "
                "New messages won’t appear in the original chat or Buddy history.",
                id="buddy-fork-notice", classes="card-hint", markup=False,
            )
            yield Static("enter fork chat · esc back", classes="card-hint", markup=False)

    def action_fork(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)
