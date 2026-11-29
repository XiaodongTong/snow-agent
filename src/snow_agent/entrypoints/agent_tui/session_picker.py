"""Saved-session picker modal and ``/sessions`` listing formatter.

Pure presentation helpers for the built-in agent's persistent sessions: the
modal is a bounded inline frame like the other pickers (no visible
scrollbars, no mouse tracking, the outer inline scroll is untouched), and the
listing formatter only shapes text. Neither imports the chat App.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from .pickers import _MODAL_INLINE_FRAME_CSS, _MODAL_SHARED_CSS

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


def format_sessions_listing(
    sessions: list[dict[str, Any]],
    current_id: str | None = None,
    *,
    show_cwd: bool = False,
) -> str:
    """The ``/sessions`` text block: one compact row per saved session."""
    lines = [f"saved agent sessions ({len(sessions)}):"]
    for session in sessions:
        marker = "● " if session.get("session_id") == current_id else "  "
        active = " [in use]" if session.get("active") else ""
        title = session.get("title") or "(untitled)"
        lines.append(
            f"{marker}{str(session.get('session_id', ''))[:10]}"
            f"  {_local_hhmm(session.get('updated_at'))}"
            f"  {session.get('turn_count', 0)}t"
            f"  {title}{active}"
        )
        if show_cwd:
            lines.append(f"    cwd {session.get('cwd')}")
    lines.append("resume with /resume [ID]; ids complete via 'agent sessions list'.")
    return "\n".join(lines)


class SessionPickerScreen(ModalScreen[str | None]):
    """Bounded inline modal to pick one saved session to resume.

    Dismisses with the chosen ``session_id`` (or ``None`` on cancellation).
    Focus stays in the search input; up/down move the option highlight, and
    every list row carries the session's id so selection is exact even when
    the displayed label is shortened.
    """

    CSS = (
        """
    SessionPickerScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #session-picker {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: 13;
        border-top: solid $accent;
        padding: 0 1;
    }
    #session-picker-search {
        border: none;
        background: $panel;
        padding: 0 1;
        height: 1;
    }
    #session-picker-status {
        height: auto;
        color: $text-muted;
    }
    #session-picker OptionList {
        height: 1fr;
        min-height: 4;
        border: none;
        background: $panel 40%;
        margin-top: 1;
        scrollbar-size: 0 0;
    }
    #session-picker OptionList > .option-list--option-highlighted {
        color: $block-cursor-foreground;
        background: $block-cursor-background;
        text-style: $block-cursor-text-style;
    }
    """
        + _MODAL_SHARED_CSS
    )

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        sessions: list[dict[str, Any]],
        current_id: str | None,
        cancel_exit_window: Any,
    ) -> None:
        super().__init__()
        self._sessions = list(sessions)
        self._current_id = current_id
        self._cancel_exit_window = cancel_exit_window

    def compose(self) -> ComposeResult:
        with Vertical(id="session-picker"):
            with Horizontal(classes="picker-header"):
                yield Static("Resume session", classes="picker-title", markup=False)
                yield Static("", id="session-picker-status", classes="picker-count", markup=False)
            yield Input(
                placeholder="filter by id, title, summary or model…",
                id="session-picker-search",
            )
            yield OptionList(id="session-picker-options")
            yield Static(
                "↑/↓ select · enter resume · esc cancel", classes="picker-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(
            self.query_one("#session-picker-search", Input).focus
        )

    def set_exit_hint(self, text: str | None) -> None:
        try:
            hint = self.query_one("#modal-exit-hint", Static)
        except Exception:  # noqa: BLE001 - teardown races
            return
        hint.update(text or "")
        hint.display = bool(text)

    def on_key(self, event: Any) -> None:
        if event.key != "ctrl+c":
            self._cancel_exit_window()
        try:
            search = self.query_one("#session-picker-search", Input)
            option_list = self.query_one("#session-picker-options", OptionList)
        except Exception:  # noqa: BLE001 - teardown races
            return
        if self.focused is search:
            if event.key == "down":
                option_list.action_cursor_down()
                event.stop()
                event.prevent_default()
            elif event.key == "up":
                option_list.action_cursor_up()
                event.stop()
                event.prevent_default()
            elif event.key == "pagedown":
                option_list.action_page_down()
                event.stop()
                event.prevent_default()
            elif event.key == "pageup":
                option_list.action_page_up()
                event.stop()
                event.prevent_default()

    def on_mouse_down(self, _event: Any) -> None:
        self._cancel_exit_window()

    def _label(self, session: dict[str, Any]) -> str:
        marker = "● " if session.get("session_id") == self._current_id else "  "
        active = " [in use]" if session.get("active") else ""
        title = session.get("title") or "(untitled)"
        return (
            f"{marker}{str(session.get('session_id', ''))[:10]}"
            f"  {_local_hhmm(session.get('updated_at'))}"
            f"  {session.get('turn_count', 0)}t"
            f"  {title}{active}"
        )

    def _populate(self, query: str) -> None:
        option_list = self.query_one("#session-picker-options", OptionList)
        option_list.clear_options()
        needle = query.strip().lower()
        shown = 0
        for session in self._sessions:
            if needle:
                haystack = " ".join(
                    str(session.get(field, "") or "").lower()
                    for field in ("session_id", "title", "summary", "model_id")
                )
                if needle not in haystack:
                    continue
            option_list.add_option(self._make_option(session))
            shown += 1
        if shown:
            option_list.highlighted = 0  # newest match preselected
        else:
            option_list.highlighted = None
        status = self.query_one("#session-picker-status", Static)
        status.update(f"{shown} sessions" if shown else f"no session matches {query.strip()!r}")

    def _make_option(self, session: dict[str, Any]) -> Option:
        return Option(self._label(session), id=session.get("session_id"))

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
