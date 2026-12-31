"""Shared frame, keyboard navigation and one-line rows for inline cards."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Offset, Region, Size
from textual.layout import WidgetPlacement
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from .presentation import fitted_row, heading


def inline_input_css(selector: str, *, margin: str = "0") -> str:
    """Restrained underline input style shared by inline pickers and setup forms."""
    return f"""
{selector} {{
    border: none;
    border-bottom: solid $border-blurred;
    background: transparent;
    color: $foreground;
    padding: 0;
    height: 2;
    margin: {margin};
}}
{selector}:focus {{
    border-bottom: solid $accent;
    background-tint: transparent;
}}
{selector}:focus > .input--placeholder {{
    color: $text-muted;
}}
{selector}:focus > .input--cursor {{
    color: $accent;
    background: ansi_black;
    text-style: reverse;
}}
"""


# Other cards can load these rules after the model picker. Keep the shared
# selector less specific than the picker's full-viewport height rule.
CARD_CSS = """
.inline-modal {
    height: auto;
    align: center top;
    background: ansi_default;
    scrollbar-size: 0 0;
}
.inline-card {
    width: 94%;
    max-width: 88;
    height: auto;
    max-height: 100vh;
    border: round $border-blurred;
    padding: 0 1;
    background: transparent;
    scrollbar-size: 0 0;
}
ListCard > PickerList, ListCard > VerticalScroll {
    height: auto;
    scrollbar-size: 0 0;
}
.card-header {
    height: auto;
}
.card-title {
    width: 1fr;
    height: auto;
    color: $accent;
    text-style: bold;
}
.card-count {
    width: auto;
    height: auto;
    color: $text-muted;
    text-wrap: nowrap;
}
.card-hint {
    height: auto;
    color: $text-muted;
}
""" + inline_input_css(".card-field", margin="1 0 0 0")


class ListCard(Vertical):
    """Fit scrollable content between the card's other controls."""

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        # Include terminal height in the arrangement cache key even when a
        # fixed-height input would make Textual measure at zero height.
        return self.arrange(Size(width, viewport.height)).total_region.height

    def process_layout(self, placements: list[WidgetPlacement]) -> list[WidgetPlacement]:
        # Textual has already measured the wrapped hints, fields and margins.
        # Take any overflow out of the scrolling body and move the footer up.
        if not placements:
            return placements
        last = placements[-1]
        height = last.region.bottom + last.margin.bottom + self.styles.gutter.height
        overflow = height - self.app.size.height
        if overflow <= 0:
            return placements
        for index, placement in enumerate(placements):
            body = placement.widget
            if not isinstance(body, (PickerList, VerticalScroll)):
                continue
            region = placement.region
            available = min(region.height, max(1, region.height - overflow))
            if isinstance(body, PickerList):
                available = body.visible_height(available)
            placements[index] = placement._replace(region=region._replace(height=available))
            placements[index + 1:] = WidgetPlacement.translate(
                placements[index + 1:], Offset(0, available - region.height)
            )
            overflow -= region.height - available
            if overflow <= 0:
                break
        return placements


class InlineCardScreen(ModalScreen[Any]):
    """Place the card in the inline region without painting a backdrop."""

    SCOPED_CSS = False
    CSS = CARD_CSS

    def __init__(self, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(classes="inline-modal")
        self._cancel_exit_window = cancel_exit_window

    def on_key(self, event: events.Key) -> None:
        self._cancel_exit_window()
        if isinstance(self.focused, Input):
            try:
                self.query_one(PickerList).navigate(event)
            except NoMatches:
                pass

    def on_mouse_down(self) -> None:
        self._cancel_exit_window()


class ChoiceScreen(InlineCardScreen):
    """Keep decisions accessible while paging through long explanations."""

    BINDINGS = [
        Binding("pageup", "details(-1)", "Previous page", priority=True),
        Binding("pagedown", "details(1)", "Next page", priority=True),
    ]

    def action_details(self, direction: int) -> None:
        details = self.query_one(VerticalScroll)
        if direction < 0:
            details.scroll_page_up(animate=False)
        else:
            details.scroll_page_down(animate=False)


class MaskedKeyInput(Input):
    """Keep the masked caret visible even when a resize clips the field."""

    DEFAULT_CSS = """
    MaskedKeyInput:focus {
        color: $accent;
        background-tint: transparent;
    }
    MaskedKeyInput:focus > .input--placeholder {
        color: $secondary;
    }
    MaskedKeyInput:focus > .input--cursor {
        color: $accent;
        background: ansi_black;
        text-style: reverse;
    }
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(password=True, **kwargs)
        self.cursor_blink = False

    def on_resize(self) -> None:
        # A masked character occupies one cell. The selection watcher only
        # scrolls the caret into view when its position changes.
        self.scroll_to_region(
            Region(self.cursor_position, 0, 1, 1), force=True, animate=False, immediate=True
        )
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset


class PickerOption(Option):
    def __init__(
        self,
        label: str | Text,
        *,
        id: str | None = None,
        details: tuple[tuple[str, int], ...] = (),
        keep_details: bool = False,
        suffix: Text | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(label, id=id, disabled=disabled)
        self.label = label if isinstance(label, Text) else Text(label)
        self.details = details
        self.keep_details = keep_details
        self.suffix = suffix

    def row(self, width: int, *, highlighted: bool) -> Text:
        marker = heading("❯ ") if highlighted and not self.disabled else Text("  ")
        title = self.label.copy()
        if highlighted and not self.disabled:
            title.stylize("bold")
        marker.append_text(
            fitted_row(
                title, self.details, width - marker.cell_len,
                keep_details=self.keep_details, title_suffix=self.suffix,
            )
        )
        return marker


class PickerList(OptionList):
    """Use the stock option navigation with a selection marker and item position."""

    DEFAULT_CSS = """
    PickerList {
        height: auto;
        border: none;
        padding: 0;
        background: transparent;
        background-tint: transparent;
        scrollbar-size: 0 0;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        & > .option-list--option {
            padding: 0;
        }
        &:focus {
            border: none;
            background-tint: transparent;
        }
        & > .option-list--option-highlighted,
        &:focus > .option-list--option-highlighted {
            color: $foreground;
            background: transparent;
            text-style: none;
        }
        & > .option-list--option-hover {
            background: transparent;
        }
    }
    """

    def __init__(self, *, id: str, counter: Static, noun: str) -> None:
        self.counter = counter
        self.noun = noun
        self._positions: dict[int, int] = {}
        self._marked: int | None = None
        self._empty = ""
        super().__init__(id=id, markup=False)

    def set_rows(
        self, options: Iterable[PickerOption], *, selected: int | None = None, empty: str = ""
    ) -> None:
        rows = list(options)
        self._positions = {
            index: position
            for position, index in enumerate(
                (index for index, row in enumerate(rows) if not row.disabled), 1
            )
        }
        self._empty = empty
        self._marked = None
        self.clear_options()
        self.add_options(rows)
        self.highlighted = (
            selected if selected in self._positions else next(iter(self._positions), None)
        )
        self._update_rows()

    def _update_position(self) -> None:
        total = len(self._positions)
        position = self._positions.get(self.highlighted)
        if position is None:
            self.counter.update(f"{total} {self.noun}" if total else self._empty)
        else:
            self.counter.update(f"{position}/{total} · {self.noun}")

    def _render_row(self, index: int) -> None:
        option = self.get_option_at_index(index)
        if isinstance(option, PickerOption):
            width = self.scrollable_content_region.width or 80
            self.replace_option_prompt_at_index(
                index, option.row(width, highlighted=index == self.highlighted)
            )

    def update_suffix(self, index: int, suffix: Text | None) -> None:
        """Refresh a single suffix without resetting selection or scroll position."""
        option = self.get_option_at_index(index)
        if isinstance(option, PickerOption):
            option.suffix = suffix
            self._render_row(index)

    def _update_rows(self) -> None:
        for index in range(self.option_count):
            self._render_row(index)
        self._marked = self.highlighted
        self._update_position()

    def on_resize(self) -> None:
        self._update_rows()
        self.scroll_to_highlight()

    def _row_lines(self, index: int) -> int:
        prompt = self.get_option_at_index(index).prompt
        plain = getattr(prompt, "plain", None)
        if not isinstance(plain, str):
            plain = str(prompt)
        return max(1, len(plain.splitlines()))

    def visible_height(self, available: int) -> int:
        """Keep multi-line entries whole when at least one entry fits."""
        lines = 0
        for index in range(self.option_count):
            row = self._row_lines(index)
            if lines + row > available:
                return lines or available
            lines += row
        return lines

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return self.visible_height(viewport.height)

    def watch_highlighted(self, highlighted: int | None) -> None:
        if self._marked is not None and self._marked < self.option_count:
            self._render_row(self._marked)
        if highlighted is not None and highlighted != self._marked:
            self._render_row(highlighted)
        self._marked = highlighted
        self._update_position()
        super().watch_highlighted(highlighted)

    def navigate(self, event: events.Key) -> None:
        """Let a filter input keep focus while its list handles navigation."""
        action = {
            "up": self.action_cursor_up,
            "down": self.action_cursor_down,
            "pageup": self.action_page_up,
            "pagedown": self.action_page_down,
        }.get(event.key)
        if action is not None:
            action()
            event.stop()
            event.prevent_default()
