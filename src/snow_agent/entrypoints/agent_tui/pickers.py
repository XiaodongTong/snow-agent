"""Result-returning model, thinking, history and help modals."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static

from ...core.agent_usage import resolve_context_windows
from .commands import CHAT_COMMANDS, KEY_HELP
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .presentation import SEPARATOR, heading, muted

#: Thinking-picker results: plain ``None`` cannot separate "confirmed the
#: provider default" from "cancelled the page", so the flow uses sentinels.
_THINKING_DEFAULT = object()
_THINKING_CANCEL = object()


class ModelPickerScreen(InlineCardScreen):
    """Searchable modal model selection, grouped by provider.

    The result is ``(entry, thinking)`` on confirmation, ``None`` on
    cancellation. Focus stays in the search input while up/down move the
    option highlight (skipping disabled provider headers). The thinking
    page opens on top of this screen, so cancelling it returns here with
    nothing applied; only a confirmed thinking choice dismisses this screen.
    """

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
        super().__init__(cancel_exit_window)
        self._groups = groups
        self._current_id = current_id
        self._current_thinking = current_thinking
        from ...core.agent_models import thinking_choices

        self._entries_by_id = {entry.id: entry for _, entries in groups for entry in entries}
        entries = tuple(self._entries_by_id.values())
        self._windows_by_id = {
            entry.id: window
            for entry, (window, _) in zip(entries, resolve_context_windows(entries), strict=True)
        }
        self._choices_by_id = {
            entry_id: thinking_choices(entry) for entry_id, entry in self._entries_by_id.items()
        }

    def compose(self) -> ComposeResult:
        status = Static("", id="model-picker-status", classes="card-count", markup=False)
        with Vertical(id="model-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Select model", classes="card-title", markup=False)
                yield status
            yield Input(
                placeholder="Filter by provider, name or ID…",
                id="picker-search",
                classes="card-field",
            )
            yield PickerList(id="model-picker-options", counter=status, noun="models")
            yield Static(
                "↑/↓ select · enter confirm · esc cancel", classes="card-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(self.query_one("#picker-search", Input).focus)

    def _populate(self, query: str) -> None:
        option_list = self.query_one("#model-picker-options", PickerList)
        needle = query.strip().casefold()
        options = []
        selected = None
        for label, entries in self._groups:
            if needle and needle not in label.casefold():
                entries = tuple(
                    entry
                    for entry in entries
                    if needle in entry.id.casefold()
                    or needle in entry.model.casefold()
                    or needle in entry.display_provider.casefold()
                )
                if not entries:
                    continue
            options.append(PickerOption(heading(label), disabled=True))
            for entry in entries:
                current = entry.id == self._current_id
                if current:
                    selected = len(options)
                window = self._windows_by_id[entry.id]
                label = Text(entry.id)
                if entry.model not in (entry.id, entry.id.rsplit("/", 1)[-1]):
                    label.append_text(muted(f"{SEPARATOR}{entry.model}"))
                options.append(
                    PickerOption(
                        label,
                        id=entry.id,
                        details=(
                            ("Current" if current else "", 7),
                            (
                                "Thinking"
                                if entry.reasoning or self._choices_by_id[entry.id]
                                else "",
                                8,
                            ),
                            (f"{window:,} ctx" if window else "", 13),
                        ),
                    )
                )
        option_list.set_rows(options, selected=selected, empty="No matching models")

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
        choices = self._choices_by_id[entry.id]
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


class ThinkingPickerScreen(InlineCardScreen):
    """Modal thinking-intensity selection for one model.

    Dismisses with a confirmed choice, ``_THINKING_DEFAULT`` for the
    provider default, or ``_THINKING_CANCEL`` - cancellation never
    applies anything.
    """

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
        super().__init__(cancel_exit_window)
        self._model_id = model_id
        self._choices = choices
        self._preselect = preselect

    def compose(self) -> ComposeResult:
        status = Static("", classes="card-count", markup=False)
        with Vertical(id="thinking-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Thinking intensity", classes="card-title", markup=False)
                yield status
            yield Static(self._model_id, classes="card-hint", markup=False)
            yield PickerList(id="thinking-picker-options", counter=status, noun="options")
            yield Static("↑/↓ select · enter confirm · esc back", classes="card-hint", markup=False)
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        option_list = self.query_one(PickerList)
        option_list.set_rows(
            [
                PickerOption("Provider default", id="default"),
                *(
                    PickerOption(choice.label.removeprefix("thinking: "), id=str(index))
                    for index, choice in enumerate(self._choices)
                ),
            ],
            selected=max(0, min(self._preselect, len(self._choices))),
        )
        self.call_after_refresh(option_list.focus)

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


class HistorySearchScreen(InlineCardScreen):
    """Ctrl+R search over this session's input history.

    Enter dismisses with the selected text (placed into the input for
    editing); esc dismisses with ``None`` leaving the draft untouched.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, history: list[str], cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(cancel_exit_window)
        self._history = list(history)

    def compose(self) -> ComposeResult:
        status = Static("", id="history-search-status", classes="card-count", markup=False)
        with Vertical(id="history-search", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Input history", classes="card-title", markup=False)
                yield status
            yield Input(placeholder="Search…", id="history-query", classes="card-field")
            yield PickerList(id="history-options", counter=status, noun="matches")
            yield Static(
                "↑/↓ select · enter restore · esc cancel", classes="card-hint", markup=False
            )
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self._populate("")
        self.call_after_refresh(self.query_one("#history-query", Input).focus)

    def _populate(self, query: str) -> None:
        option_list = self.query_one("#history-options", PickerList)
        needle = query.strip().casefold()
        rows = []
        for index in range(len(self._history) - 1, -1, -1):
            text = self._history[index]
            if needle and needle not in text.casefold():
                continue
            label = muted(" ↵ ").join(Text(part) for part in text.expandtabs(4).split("\n"))
            rows.append(PickerOption(label, id=str(index)))
        option_list.set_rows(rows, empty="No matching history")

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


class HelpScreen(InlineCardScreen):
    """The ``?`` / ``/help`` shortcut help: session, commands and keys."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", show=False),
        Binding("question_mark", "close", show=False),
    ]

    def __init__(
        self, session_info: list[tuple[str, str]], cancel_exit_window: Callable[[], None]
    ) -> None:
        super().__init__(cancel_exit_window)
        self._session_info = session_info

    CSS = (
        InlineCardScreen.CSS
        + """
    #help-scroll {
        height: auto;
        max-height: 68vh;
        scrollbar-size: 0 0;
    }
    .help-section {
        height: auto;
        margin-bottom: 1;
    }
    .help-row {
        height: auto;
    }
    .help-label {
        width: 20;
        max-width: 45%;
        height: auto;
        padding-right: 1;
    }
    .help-description {
        width: 1fr;
        height: auto;
    }
    """
    )

    def compose(self) -> ComposeResult:
        with Vertical(id="help-screen", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Help", classes="card-title", markup=False)
                yield Static("", id="help-position", classes="card-count", markup=False)
            with VerticalScroll(id="help-scroll"):
                yield self._section("Session", self._session_info)
                yield self._section(
                    "Commands", [(cmd["usage"], cmd["description"]) for cmd in CHAT_COMMANDS]
                )
                yield self._section("Keyboard shortcuts", KEY_HELP)
                yield Static(
                    muted(
                        "Prefix a slash command with \\ to send it as text. "
                        "Use your terminal to scroll back, select and copy."
                    ),
                    markup=False,
                )
            yield Static(f"↑/↓ scroll{SEPARATOR}esc close", classes="card-hint", markup=False)
            yield Static("", id="modal-exit-hint", markup=False)

    @staticmethod
    def _section(title: str, rows: list[tuple[str, str]]) -> Vertical:
        return Vertical(
            Static(heading(title), markup=False),
            *(
                Horizontal(
                    Static(heading(label), classes="help-label", markup=False),
                    Static(muted(description), classes="help-description", markup=False),
                    classes="help-row",
                )
                for label, description in rows
            ),
            classes="help-section",
        )

    def on_mount(self) -> None:
        scroll = self.query_one("#help-scroll", VerticalScroll)
        self.watch(scroll, "scroll_y", self._update_position)
        self.watch(scroll, "virtual_size", self._update_position)
        self.call_after_refresh(scroll.focus)

    def on_resize(self) -> None:
        self.call_after_refresh(self._update_position)

    def _update_position(self) -> None:
        scroll = self.query_one("#help-scroll", VerticalScroll)
        counter = self.query_one("#help-position", Static)
        total = scroll.virtual_size.height
        visible = scroll.scrollable_content_region.height
        top = scroll.scroll_offset.y + 1
        bottom = min(total, top + visible - 1)
        counter.update(f"{top}–{bottom}/{total}" if total > visible > 0 else "")

    def action_close(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)
