"""Saved-session picker modal and ``/sessions`` listing formatter.

Pure presentation helpers for the built-in agent's persistent sessions: the
modal is a bounded inline frame like the other pickers (no visible
scrollbars, no mouse tracking, the outer inline scroll is untouched), and the
listing formatter only shapes text. Neither imports the chat App.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, OptionList, Static

from .inline_card import InlineCardScreen, PickerList, PickerOption
from .presentation import fitted_row, heading, muted

#: Sessions shown by ``/sessions`` and the picker in one shot.
SESSIONS_LISTING_LIMIT = 10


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


def _session_columns(session: dict[str, Any]) -> tuple[tuple[str, int], ...]:
    return (
        (str(session.get("session_id", ""))[:10], 10),
        (_local_hhmm(session.get("updated_at")), 11),
        (f"{session.get('turn_count', 0)}t", 4),
        ("In use" if session.get("active") else "", 6),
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
        rows.append(fitted_row(title, _session_columns(session), width))
        if show_cwd:
            rows.append(muted(f"  Workspace · {session.get('cwd')}"))
    if not rows:
        return [muted("No saved agent sessions yet.")]
    rows.append(muted("Use /resume to select a session or agent sessions list for full IDs."))
    return rows


class SessionPickerScreen(InlineCardScreen):
    """Select a session by ID while the filter keeps keyboard focus."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        sessions: list[dict[str, Any]],
        current_id: str | None,
        cancel_exit_window: Any,
    ) -> None:
        super().__init__(cancel_exit_window)
        self._sessions = list(sessions)
        self._current_id = current_id

    def compose(self) -> ComposeResult:
        status = Static("", id="session-picker-status", classes="card-count", markup=False)
        with Vertical(id="session-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Resume session", classes="card-title", markup=False)
                yield status
            yield Input(
                placeholder="Filter by ID, title, summary or model…",
                classes="card-field",
                id="session-picker-search",
            )
            yield PickerList(id="session-picker-options", counter=status, noun="sessions")
            yield Static(
                "↑/↓ select · enter resume · esc cancel", classes="card-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(self.query_one("#session-picker-search", Input).focus)

    def _populate(self, query: str) -> None:
        option_list = self.query_one(PickerList)
        needle = query.strip().casefold()
        rows = []
        for session in self._sessions:
            if needle:
                haystack = " ".join(
                    str(session.get(field, "") or "").casefold()
                    for field in ("session_id", "title", "summary", "model_id")
                )
                if needle not in haystack:
                    continue
            rows.append(
                PickerOption(
                    _session_title(session, self._current_id),
                    id=session.get("session_id"),
                    details=_session_columns(session),
                )
            )
        option_list.set_rows(rows, empty="No matching sessions")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "session-picker-search":
            self._cancel_exit_window()
            self._populate(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "session-picker-search":
            self._cancel_exit_window()
            self._select_highlighted()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        self._select_highlighted()

    def _select_highlighted(self) -> None:
        option_list = self.query_one("#session-picker-options", OptionList)
        highlighted = option_list.highlighted
        if highlighted is None:
            return
        option = option_list.get_option_at_index(highlighted)
        if option.disabled or option.id is None:
            return
        self.dismiss(str(option.id))

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)
