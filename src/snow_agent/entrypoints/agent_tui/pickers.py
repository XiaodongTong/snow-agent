"""Result-returning model, thinking, history and help modals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static

from ...core.agent_models import (
    ModelEntry,
    ThinkingChoice,
    default_thinking,
    default_thinking_from_options,
    thinking_choices_from_options,
)
from ...core.agent_session_store import FREQUENT_MODEL_LIMIT, ModelFavorites
from ...core.agent_usage import resolve_context_windows
from ...core.errors import SnowError
from .commands import CHAT_COMMANDS, KEY_HELP
from .inline_card import CARD_CSS, InlineCardScreen, PickerList, PickerOption
from .palette import SNOW_COLORS
from .presentation import SEPARATOR, heading, model_name, muted

#: Thinking-picker cancellation: ``None`` cannot separate "confirmed the
#: lowest choice" from "cancelled the page", so the flow uses a sentinel.
_THINKING_CANCEL = object()

#: The ``/model-buddy`` Favorites row that keeps a Buddy on the chat model;
#: its result is ``(None, None)``. Not a model id, so it cannot collide.
FOLLOW_CHAT_ID = "@follow"


def thinking_picker_choices(options: Any) -> list[ThinkingChoice | None]:
    choices = thinking_choices_from_options(options)
    if choices and default_thinking_from_options(options) is None:
        return [None, *choices]
    return list(choices)


def thinking_label(choice: ThinkingChoice | None) -> str:
    return choice.label.removeprefix("thinking: ") if choice else "Use endpoint settings"


def thinking_preselect(
    entry: ModelEntry, choices: list[ThinkingChoice | None],
    current: ThinkingChoice | None, current_id: str | None,
) -> int:
    """The row the thinking page opens on: the intensity in use when this
    model offers the same one, otherwise the one the model starts on."""
    if choices[0] is None and entry.id != current_id:
        return 0  # Never carry an unverified level across models.
    for index, choice in enumerate(choices):
        if choice == current:
            return index
    default = default_thinking(entry)
    return next(index for index, choice in enumerate(choices) if choice == default)


class _ModelScreen(InlineCardScreen):
    """Use the terminal viewport for both steps while staying in inline mode."""

    CSS = CARD_CSS + """
    ModelPickerScreen.inline-modal, ThinkingPickerScreen.inline-modal {
        height: 100vh;
        overflow: hidden;
    }
    .model-page {
        height: 100%;
        padding: 0 1;
    }
    .model-page .card-header, #model-tabs {
        height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #model-tabs {
        height: 2;
        border-bottom: solid $border-blurred;
    }
    .model-page .card-field {
        margin: 0;
    }
    .model-page PickerList {
        height: 1fr;
        min-height: 1;
    }
    .model-keys {
        height: auto;
        color: $text-muted;
        border-top: solid $border-blurred;
    }
    """


def _tab_labels(labels: list[str], active: int, width: int) -> Text:
    """Fit a contiguous window of tabs, always keeping the active label visible."""
    title = heading(labels[active])
    title.truncate(max(1, width - 6), overflow="ellipsis")
    line = heading("[").append_text(title).append("]")
    start = end = active
    for step in (1, -1):
        while 0 <= (index := (end if step > 0 else start) + step) < len(labels):
            tab = muted(labels[index])
            left, right = min(index, start), max(index, end)
            reserve = (2 if left else 0) + (2 if right < len(labels) - 1 else 0)
            if line.cell_len + tab.cell_len + 3 + reserve > width:
                break
            start, end = left, right
            if step > 0:
                line.append("   ").append_text(tab)
            else:
                line = tab.append("   ").append_text(line)
    if start:
        line = muted("… ").append_text(line)
    if end < len(labels) - 1:
        line.append_text(muted(" …"))
    return line


class _ModelFilter(Input):
    def check_consume_key(self, key: str, character: str | None) -> bool:
        # Let the picker handle a typed star, without changing paste handling.
        return character != "*" and super().check_consume_key(key, character)


class ModelPickerScreen(_ModelScreen):
    """Browse frequent models and provider tabs with a searchable list."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("right", "switch_tab(1)", "Next tab", priority=True),
        Binding("left", "switch_tab(-1)", "Previous tab", priority=True),
        Binding("ctrl+f,asterisk", "toggle_star", "Toggle favorite", priority=True),
    ]

    def __init__(
        self,
        groups: list[tuple[str, tuple[ModelEntry, ...]]],
        current_id: str | None,
        current_thinking: ThinkingChoice | None,
        cancel_exit_window: Callable[[], None],
        *,
        favorites: ModelFavorites,
        set_pin: Callable[[str, bool], tuple[str, ...]],
        follow: str | None = None,
    ) -> None:
        super().__init__(cancel_exit_window)
        self._groups = groups
        self._labels = ["Favorites", *(label for label, _ in groups)]
        self._active = 0
        self._favorites = favorites
        self._set_pin = set_pin
        self._current_id = current_id
        self._current_thinking = current_thinking
        #: ``/model-buddy``: a leading Favorites row that keeps following the
        #: chat model, labelled ``follow``; ``None`` for the ``/model`` picker.
        self._follow = follow
        self._providers = {entry.id: label for label, entries in groups for entry in entries}
        self._provider_width = min(22, max(map(cell_len, self._providers.values()), default=0))
        self._entries_by_id = {entry.id: entry for _, entries in groups for entry in entries}
        entries = tuple(self._entries_by_id.values())
        self._windows_by_id = {
            entry.id: window
            for entry, (window, _) in zip(entries, resolve_context_windows(entries), strict=True)
        }
        self._choices_by_id = {
            entry_id: thinking_picker_choices(entry.reasoning_options)
            for entry_id, entry in self._entries_by_id.items()
        }

    def compose(self) -> ComposeResult:
        status = Static("", id="model-picker-status", classes="card-count", markup=False)
        with Vertical(id="model-picker", classes="model-page"):
            with Horizontal(classes="card-header"):
                yield Static("Select model", classes="card-title", markup=False)
                yield status
            yield Static("", id="model-tabs", markup=False)
            search = _ModelFilter(
                select_on_focus=False,
                placeholder="Search all providers by name or ID…",
                id="picker-search",
                classes="card-field",
            )
            search.cursor_blink = False
            yield search
            yield PickerList(id="model-picker-options", counter=status, noun="models")
            yield Static("", id="model-hint", classes="model-keys", markup=False)

    def on_mount(self) -> None:
        self._show_tabs()
        self._populate("")
        self.call_after_refresh(self.query_one("#picker-search", Input).focus)

    def on_resize(self) -> None:
        self._show_tabs()

    def _show_tabs(self) -> None:
        searching = self.query_one("#picker-search", Input).value.strip()
        self._labels[0] = "Search all" if searching else "Favorites"
        self.query_one("#model-tabs", Static).update(
            _tab_labels(self._labels, self._active, self.app.size.width - 2)
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "switch_tab":
            return not self._editing_filter
        return super().check_action(action, parameters)

    def action_switch_tab(self, delta: int) -> None:
        self._cancel_exit_window()
        self._active = (self._active + delta) % len(self._labels)
        self._show_tabs()
        search = self.query_one("#picker-search", Input)
        search.placeholder = (
            "Filter this provider by name or ID…" if self._active
            else "Search all providers by name or ID…"
        )
        self._populate(search.value)

    def _matches(self, needle: str) -> list[ModelEntry]:
        if self._active:
            entries = self._groups[self._active - 1][1]
        elif needle:
            entries = tuple(self._entries_by_id.values())
        else:
            ids = self._favorites.frequent or (self._current_id,)
            return [self._entries_by_id[key] for key in ids if key in self._entries_by_id]
        return [
            entry for entry in entries
            if not needle or any(
                needle in value.casefold()
                for value in (entry.id, entry.model, entry.provider, self._providers[entry.id])
            )
        ]

    def _pin_marker(self, model_id: str) -> Text | None:
        if model_id in self._favorites.pinned:
            return Text(" ★", style=f"not bold {SNOW_COLORS['favorite']}")
        return None

    def _populate(self, query: str, preferred: str | None = None) -> None:
        option_list = self.query_one("#model-picker-options", PickerList)
        options = []
        selected = None
        target = preferred or self._current_id
        needle = query.strip().casefold()
        following = self._follow is not None and not self._active
        if following and (not needle or needle in self._follow.casefold()):
            # Following the chat model is the Buddy's unset state, so it leads
            # the Favorites page and carries the Current mark when nothing is set.
            options.append(
                PickerOption(
                    self._follow,
                    id=FOLLOW_CHAT_ID,
                    details=(
                        ("", self._provider_width),
                        ("Current" if target is None else "", 7),
                        ("", 8),
                        ("", 13),
                    ),
                )
            )
            if target is None:
                selected = 0
        for entry in self._matches(needle):
            if entry.id == target:
                selected = len(options)
            name = model_name(entry)
            label = Text(name)
            if entry.model not in (entry.id, name):
                label.append_text(muted(f"{SEPARATOR}{entry.model}"))
            window = self._windows_by_id[entry.id]
            choices = self._choices_by_id[entry.id]
            has_thinking = entry.reasoning or (bool(choices) and choices[0] is not None)
            details = []
            if not self._active:
                details.append((self._providers[entry.id], self._provider_width))
            details.extend([
                ("Current" if entry.id == self._current_id else "", 7),
                ("Thinking" if has_thinking else "", 8),
                (f"{window:,} ctx" if window else "", 13),
            ])
            options.append(
                PickerOption(
                    label, id=entry.id, details=tuple(details), suffix=self._pin_marker(entry.id)
                )
            )
        option_list.set_rows(options, selected=selected, empty="No matching models")
        self._update_hint()

    def _selected_id(self) -> str | None:
        options = self.query_one("#model-picker-options", PickerList)
        if options.highlighted is None:
            return None
        return options.get_option_at_index(options.highlighted).id

    def on_option_list_option_highlighted(self) -> None:
        self._update_hint()

    @property
    def _editing_filter(self) -> bool:
        return isinstance(self.focused, Input) and bool(self.focused.value)

    def on_descendant_focus(self) -> None:
        self._update_hint()

    def _update_hint(self, message: str = "") -> None:
        model_id = self._selected_id()
        items = ["tab list" if self._editing_filter else "←/→ switch"]
        if message:
            items.append(message)
        elif model_id in self._favorites.pinned:
            items.append("ctrl+f / * unstar")
        elif model_id and model_id != FOLLOW_CHAT_ID:
            if len(self._favorites.pinned) >= FREQUENT_MODEL_LIMIT:
                items.append(f"{FREQUENT_MODEL_LIMIT} starred · unstar one first")
            else:
                items.append("ctrl+f / * star")
        items.extend(["↑/↓ select", "enter confirm", "esc cancel"])
        self.query_one("#model-hint", Static).update(SEPARATOR.join(items))

    def action_toggle_star(self) -> None:
        self._cancel_exit_window()
        model_id = self._selected_id()
        if not model_id or model_id == FOLLOW_CHAT_ID:
            return
        pinned = model_id not in self._favorites.pinned
        try:
            pins = self._set_pin(model_id, pinned)
        except SnowError as err:
            self._update_hint(err.message)
            return
        changed = set(self._favorites.pinned) ^ set(pins)
        self._favorites = replace(self._favorites, pinned=pins)
        query = self.query_one("#picker-search", Input).value
        if not self._active and not query.strip():
            self._populate(query, preferred=model_id)
            return
        options = self.query_one(PickerList)
        for index, option in enumerate(options.options):
            if option.id in changed:
                options.update_suffix(index, self._pin_marker(option.id))
        self._update_hint()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "picker-search":
            self._cancel_exit_window()
            self._show_tabs()
            self._populate(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "picker-search":
            self._cancel_exit_window()
            self._select_highlighted()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        self._select_highlighted()

    def _select_highlighted(self) -> None:
        model_id = self._selected_id()
        if model_id is None:
            return
        if model_id == FOLLOW_CHAT_ID:
            self.dismiss((None, None))  # back on the chat model: no intensity of its own
            return
        entry = self._entries_by_id[model_id]
        choices = self._choices_by_id[entry.id]
        if not choices:
            self.dismiss((entry, None))
            return
        self.app.push_screen(
            ThinkingPickerScreen(
                entry.id,
                choices,
                thinking_preselect(entry, choices, self._current_thinking, self._current_id),
                self._cancel_exit_window,
            ),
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
            self.dismiss((entry, choice))

        return _apply

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class ThinkingPickerScreen(_ModelScreen):
    """Modal thinking-intensity selection for one model.

    Dismisses with the confirmed choice or ``_THINKING_CANCEL`` -
    cancellation never applies anything.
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
        with Vertical(id="thinking-picker", classes="model-page"):
            with Horizontal(classes="card-header"):
                yield Static("Thinking intensity", classes="card-title", markup=False)
                yield status
            hint = " · Manual levels are unverified" if None in self._choices else ""
            yield Static(self._model_id + hint, classes="card-hint", markup=False)
            yield PickerList(id="thinking-picker-options", counter=status, noun="options")
            yield Static(
                "↑/↓ select · enter confirm · esc back", classes="model-keys", markup=False
            )

    def on_mount(self) -> None:
        option_list = self.query_one(PickerList)
        option_list.set_rows(
            [
                PickerOption(thinking_label(choice), id=str(index))
                for index, choice in enumerate(self._choices)
            ],
            selected=max(0, min(self._preselect, len(self._choices) - 1)),
        )
        self.call_after_refresh(option_list.focus)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._cancel_exit_window()
        try:
            self.dismiss(self._choices[int(event.option.id)])
        except (IndexError, ValueError, TypeError):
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
            query = Input(placeholder="Search…", id="history-query", classes="card-field")
            query.cursor_blink = False
            yield query
            yield PickerList(id="history-options", counter=status, noun="matches")
            yield Static(
                "↑/↓ select · enter restore · esc cancel", classes="card-hint", markup=False
            )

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
