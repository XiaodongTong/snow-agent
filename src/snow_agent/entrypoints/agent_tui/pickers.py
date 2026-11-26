"""Result-returning model, thinking, history and help modals."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from .commands import _command_help_lines, _key_help_lines

#: Thinking-picker results: plain ``None`` cannot separate "confirmed the
#: provider default" from "cancelled the page", so the flow uses sentinels.
_THINKING_DEFAULT = object()
_THINKING_CANCEL = object()

_MODAL_SHARED_CSS = """
.picker-header {
    height: auto;
}
.picker-title {
    width: 1fr;
    color: $accent;
    text-style: bold;
}
.picker-count {
    width: auto;
    color: $text-muted;
}
.picker-hint {
    height: auto;
    color: $text-muted;
    margin-top: 1;
}
#modal-exit-hint {
    height: auto;
    color: $warning;
    margin-top: 1;
    display: none;
}
"""

#: Bounded inline popup frame: fills the region width, no screen chrome, and
#: no visible scrollbars anywhere (content scrolls internally when needed).
#: Declaration block only - each rule interpolates it inside its own braces.
_MODAL_INLINE_FRAME_CSS = """\
    width: 100%;
    border: none;
    padding: 0;
    overflow: hidden;
    scrollbar-size: 0 0;
    background: $surface;
"""


class ModelPickerScreen(ModalScreen[Any]):
    """Searchable modal model selection, grouped by provider.

    The result is ``(entry, thinking)`` on confirmation, ``None`` on
    cancellation. Focus stays in the search input while up/down move the
    option highlight (skipping disabled provider headers). The thinking
    page opens on top of this screen, so cancelling it returns here with
    nothing applied; only a confirmed thinking choice dismisses this screen.
    """

    CSS = (
        """
    ModelPickerScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #model-picker {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: 13;
        border-top: solid $accent;
        padding: 0 1;
    }
    #picker-search {
        border: none;
        background: $panel;
        padding: 0 1;
        height: 1;
    }
    #model-picker-status {
        height: auto;
        color: $text-muted;
    }
    #model-picker OptionList {
        height: 1fr;
        min-height: 4;
        border: none;
        background: $panel 40%;
        margin-top: 1;
        scrollbar-size: 0 0;
    }
    #model-picker OptionList > .option-list--option-highlighted {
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
        groups: list[tuple[str, tuple[Any, ...]]],
        current_id: str,
        current_thinking: Any,
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__()
        self._groups = groups
        self._current_id = current_id
        self._current_thinking = current_thinking
        self._cancel_exit_window = cancel_exit_window
        self._entries_by_id: dict[str, Any] = {}
        for _label, entries in groups:
            for entry in entries:
                self._entries_by_id[entry.id] = entry

    def compose(self) -> ComposeResult:
        with Vertical(id="model-picker"):
            with Horizontal(classes="picker-header"):
                yield Static("Select model", classes="picker-title", markup=False)
                yield Static("", id="model-picker-status", classes="picker-count", markup=False)
            yield Input(placeholder="filter by provider, name or id…", id="picker-search")
            yield OptionList(id="model-picker-options")
            yield Static(
                "↑/↓ select · enter confirm · esc cancel", classes="picker-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(self.query_one("#picker-search", Input).focus)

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
            search = self.query_one("#picker-search", Input)
            option_list = self.query_one("#model-picker-options", OptionList)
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

    def _populate(self, query: str) -> None:
        from ...core.agent_models import thinking_choices

        option_list = self.query_one("#model-picker-options", OptionList)
        option_list.clear_options()
        needle = query.strip().lower()
        shown = 0
        highlight_index = -1
        first_selectable = -1
        for label, entries in self._groups:
            group_matched = needle in label.lower()
            if needle and not group_matched:
                matching = [
                    entry
                    for entry in entries
                    if needle in entry.id.lower()
                    or needle in str(getattr(entry, "name", "") or "").lower()
                    or needle in entry.display_provider.lower()
                ]
                if not matching:
                    continue
                entries = matching
            option_list.add_option(Option(f"── {label} ──", disabled=True))
            for entry in entries:
                index = option_list.option_count  # index of the option below
                marker = "● " if entry.id == self._current_id else "  "
                suffix = " · thinking" if thinking_choices(entry) else ""
                retire_date = getattr(entry, "retire_date", None)
                if retire_date:
                    suffix += f" · retires {retire_date}"
                option_list.add_option(Option(f"{marker}{entry.id}{suffix}", id=entry.id))
                if entry.id == self._current_id:
                    highlight_index = index
                if first_selectable < 0:
                    first_selectable = index
                shown += 1
        if shown:
            option_list.highlighted = highlight_index if highlight_index >= 0 else first_selectable
        else:
            option_list.highlighted = None
        status = self.query_one("#model-picker-status", Static)
        status.update(f"{shown} models" if shown else f"no model matches {query.strip()!r}")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "picker-search":
            self._cancel_exit_window()
            self._populate(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "picker-search":
            self._cancel_exit_window()
            self._select_highlighted()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        self._select_highlighted()

    def _select_highlighted(self) -> None:
        option_list = self.query_one("#model-picker-options", OptionList)
        highlighted = option_list.highlighted
        if highlighted is None:
            return
        option = option_list.get_option_at_index(highlighted)
        if option.disabled or option.id is None:
            return
        entry = self._entries_by_id.get(option.id)
        if entry is None:
            return
        from ...core.agent_models import thinking_choices

        choices = thinking_choices(entry)
        if not choices:
            self.dismiss((entry, None))
            return
        if entry.id == self._current_id and self._current_thinking is not None:
            preselect = next(
                (
                    index + 1
                    for index, choice in enumerate(choices)
                    if choice.label == self._current_thinking.label
                ),
                0,
            )
        else:
            preselect = 0  # provider default for a different model
        self.app.push_screen(
            ThinkingPickerScreen(entry.id, choices, preselect, self._cancel_exit_window),
            self._thinking_result(entry),
        )

    def _thinking_result(self, entry: Any) -> Callable[[Any], None]:
        def _apply(choice: Any) -> None:
            if choice is _THINKING_CANCEL:
                try:
                    self.call_after_refresh(self.query_one("#picker-search", Input).focus)
                except Exception:  # noqa: BLE001 - teardown races
                    pass
                return  # back on the list, nothing changed
            thinking = None if choice is _THINKING_DEFAULT else choice
            self.dismiss((entry, thinking))

        return _apply

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class ThinkingPickerScreen(ModalScreen[Any]):
    """Modal thinking-intensity selection for one model.

    Dismisses with a confirmed choice, ``_THINKING_DEFAULT`` for the
    provider default, or ``_THINKING_CANCEL`` - cancellation never
    applies anything.
    """

    CSS = (
        """
    ThinkingPickerScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #thinking-picker {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: auto;
        max-height: 16;
        border-top: solid $accent;
        padding: 0 1;
    }
    #thinking-picker OptionList {
        height: auto;
        max-height: 8;
        border: none;
        background: $panel 40%;
        scrollbar-size: 0 0;
    }
    #thinking-picker OptionList > .option-list--option-highlighted {
        color: $block-cursor-foreground;
        background: $block-cursor-background;
        text-style: $block-cursor-text-style;
    }
    """
        + _MODAL_SHARED_CSS
    )

    BINDINGS = [
        Binding("escape", "cancel", "Back"),
    ]

    def __init__(
        self,
        model_id: str,
        choices: list[Any],
        preselect: int,
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__()
        self._model_id = model_id
        self._choices = choices
        self._preselect = preselect
        self._cancel_exit_window = cancel_exit_window

    def compose(self) -> ComposeResult:
        with Vertical(id="thinking-picker"):
            yield Static(
                f"Thinking · {self._model_id}",
                classes="picker-title",
                markup=False,
            )
            option_list = OptionList(id="thinking-picker-options")
            option_list.add_option(Option("provider default", id="default"))
            for index, choice in enumerate(self._choices):
                option_list.add_option(Option(choice.label, id=str(index)))
            yield option_list
            yield Static(
                "↑/↓ select · enter confirm · esc back", classes="picker-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        option_list = self.query_one("#thinking-picker-options", OptionList)
        option_list.highlighted = max(0, min(self._preselect, len(self._choices)))
        self.call_after_refresh(option_list.focus)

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

    def on_mouse_down(self, _event: Any) -> None:
        self._cancel_exit_window()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        option_id = event.option.id
        if option_id == "default":
            self.dismiss(_THINKING_DEFAULT)
            return
        try:
            self.dismiss(self._choices[int(option_id)])
        except (IndexError, ValueError):
            self.dismiss(_THINKING_CANCEL)

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(_THINKING_CANCEL)


class HistorySearchScreen(ModalScreen[str | None]):
    """Ctrl+R search over this session's input history.

    Enter dismisses with the selected text (placed into the input for
    editing); esc dismisses with ``None`` leaving the draft untouched.
    """

    CSS = (
        """
    HistorySearchScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #history-search {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: 12;
        border-top: solid $accent;
        padding: 0 1;
    }
    #history-query {
        border: none;
        background: $panel;
        padding: 0 1;
        height: 1;
    }
    #history-search-status {
        height: auto;
        color: $text-muted;
    }
    #history-search OptionList {
        height: 1fr;
        min-height: 4;
        border: none;
        background: $panel 40%;
        margin-top: 1;
        scrollbar-size: 0 0;
    }
    #history-search OptionList > .option-list--option-highlighted {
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

    def __init__(self, history: list[str], cancel_exit_window: Callable[[], None]) -> None:
        super().__init__()
        self._cancel_exit_window = cancel_exit_window
        self._history = list(history)

    def compose(self) -> ComposeResult:
        with Vertical(id="history-search"):
            with Horizontal(classes="picker-header"):
                yield Static("Input history", classes="picker-title", markup=False)
                yield Static("", id="history-search-status", classes="picker-count", markup=False)
            yield Input(placeholder="search…", id="history-query")
            yield OptionList(id="history-options")
            yield Static(
                "↑/↓ select · enter restore · esc cancel", classes="picker-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(self.query_one("#history-query", Input).focus)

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
            query = self.query_one("#history-query", Input)
            option_list = self.query_one("#history-options", OptionList)
        except Exception:  # noqa: BLE001 - teardown races
            return
        if self.focused is query:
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

    def _populate(self, query: str) -> None:
        option_list = self.query_one("#history-options", OptionList)
        option_list.clear_options()
        needle = query.strip().lower()
        shown = 0
        for original_index in range(len(self._history) - 1, -1, -1):
            text = self._history[original_index]
            if needle and needle not in text.lower():
                continue
            label = text.replace("\n", " ⏎ ")
            option_list.add_option(Option(label[:100], id=str(original_index)))
            shown += 1
            if shown >= 200:
                break
        if shown:
            option_list.highlighted = 0  # newest match preselected
        else:
            option_list.highlighted = None
        status = self.query_one("#history-search-status", Static)
        status.update(f"{shown} matches" if shown else f"no history matches {query.strip()!r}")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "history-query":
            self._cancel_exit_window()
            self._populate(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "history-query":
            self._cancel_exit_window()
            self._bring_back()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        self._bring_back()

    def _bring_back(self) -> None:
        option_list = self.query_one("#history-options", OptionList)
        highlighted = option_list.highlighted
        if highlighted is None:
            return
        option = option_list.get_option_at_index(highlighted)
        if option.id is None:
            return
        index = int(option.id)
        if 0 <= index < len(self._history):
            self.dismiss(self._history[index])

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """The ``?`` / ``/help`` shortcut help: session, commands and keys."""

    CSS = (
        """
    HelpScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #help-screen {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: 16;
        border-top: solid $accent;
        padding: 0 1;
    }
    #help-scroll {
        height: 1fr;
        scrollbar-size: 0 0;
    }
    .help-section {
        margin-top: 1;
    }
    """
        + _MODAL_SHARED_CSS
    )

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", show=False),
        Binding("question_mark", "close", show=False),
    ]

    def __init__(self, session_info: str, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__()
        self._cancel_exit_window = cancel_exit_window
        self._session_info = session_info

    def compose(self) -> ComposeResult:
        with Vertical(id="help-screen"):
            with Horizontal(classes="picker-header"):
                yield Static("Help", classes="picker-title", markup=False)
                yield Static("esc / ? close", classes="picker-count", markup=False)
            yield VerticalScroll(
                Static(self._session_info, markup=False),
                Static("\n".join(_command_help_lines()), markup=False, classes="help-section"),
                Static("\n".join(_key_help_lines()), markup=False, classes="help-section"),
                id="help-scroll",
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        try:
            self.call_after_refresh(self.query_one("#help-scroll", VerticalScroll).focus)
        except Exception:  # noqa: BLE001 - teardown races
            pass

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

    def on_mouse_down(self, _event: Any) -> None:
        self._cancel_exit_window()

    def action_close(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)
