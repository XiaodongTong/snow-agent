"""``/model-buddy``: the model and thinking intensity one Buddy answers with.

The flow reuses the ``/model`` pickers. With several Buddies the name comes
first; the model list then leads with a row that keeps following the chat
model, and a model is confirmed through the same thinking page. The choice
is written to ``buddies.yaml`` and applies to the Buddy's next answer; the
chat's own model and default stay untouched.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.cells import cell_len
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from ...core.agent_buddies import BuddyConfig, buddy_by_name, buddy_thinking, set_buddy_model
from ...core.errors import SnowError
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .presentation import SEPARATOR, intensity_label, model_name


def _model_text(buddy: BuddyConfig, entries: tuple[Any, ...]) -> str:
    """The name list's detail: the model in use, or that the Buddy follows the chat."""
    if buddy.model is None:
        return "follows current chat model"
    entry = next((item for item in entries if item.id == buddy.model), None)
    if entry is None:
        return buddy.model
    level = buddy_thinking(entry, buddy.thinking)
    return f"{model_name(entry)}{SEPARATOR}{intensity_label(level)}" if level else model_name(entry)


class BuddyPickerScreen(InlineCardScreen):
    """The first ``/model-buddy`` step with several Buddies: which one to set."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        buddies: tuple[BuddyConfig, ...],
        entries: tuple[Any, ...],
        active: frozenset[str],
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__(cancel_exit_window)
        self._buddies = buddies
        self._entries = entries
        self._active = active

    def compose(self) -> ComposeResult:
        status = Static("", id="buddy-picker-status", classes="card-count", markup=False)
        with Vertical(id="buddy-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Buddy model", classes="card-title", markup=False)
                yield status
            yield Static(
                "Choose the Buddy whose default model to set.", classes="card-hint", markup=False
            )
            yield PickerList(id="buddy-picker-options", counter=status, noun="buddies")
            yield Static(
                "↑/↓ select · enter continue · esc cancel", classes="card-hint", markup=False
            )

    def on_mount(self) -> None:
        details = [_model_text(buddy, self._entries) for buddy in self._buddies]
        width = max(map(cell_len, details), default=0)
        options = self.query_one(PickerList)
        enabled = [
            index for index, buddy in enumerate(self._buddies)
            if buddy.name.casefold() in self._active
        ]
        options.set_rows(
            [
                PickerOption(buddy.name, id=buddy.name, details=((text, width),))
                for buddy, text in zip(self._buddies, details, strict=True)
            ],
            selected=enabled[0] if enabled else 0,
        )
        self.call_after_refresh(options.focus)

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        self._cancel_exit_window()
        buddy = buddy_by_name(self._buddies, event.option.id or "")
        if buddy is not None:
            self.dismiss(buddy)

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class BuddyModelFlow:
    """The ``/model-buddy [NAME]`` command: name, ``/model`` pickers, then save."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def run(self, argument: str | None) -> None:
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before setting a Buddy model.", "note"
            )
            return
        self._app._input.set_draft("")
        buddies = self._app._buddies
        name = (argument or "").strip()
        if name:
            buddy = buddy_by_name(buddies, name)
            if buddy is None:
                configured = ", ".join(item.name for item in buddies) or "none"
                self._app._writer.post_line(
                    f"No configured Buddy named {name!r}. Available: {configured}.", "note"
                )
            else:
                self._open(buddy)
        elif len(buddies) > 1:
            self._app.push_screen(
                BuddyPickerScreen(
                    buddies, tuple(self._app._entries), self._app._active_buddies,
                    self._app.cancel_exit_window,
                ),
                self._picked,
            )
        elif buddies:
            self._open(buddies[0])

    def _picked(self, buddy: BuddyConfig | None) -> None:
        if buddy is None:
            self._app._input.focus()
            return
        self._open(buddy)

    def _open(self, buddy: BuddyConfig) -> None:
        """Open the model list on the Buddy's choice; the thinking page preselects its level."""
        entry = (
            next((item for item in self._app._entries if item.id == buddy.model), None)
            if buddy.model
            else None
        )
        saved = buddy_thinking(entry, buddy.thinking) if entry is not None else None
        follow = f"Follow current chat model ({model_name(self._app.current_entry)})"
        self._app.push_screen(
            self._app._model_flow.picker(buddy.model, saved, follow=follow),
            self._model_picked(buddy),
        )

    def _model_picked(self, buddy: BuddyConfig) -> Callable[[Any], None]:
        def apply(result: Any) -> None:
            self._app._input.focus()
            if result is None:
                return  # cancelled: nothing changes
            entry, thinking = result
            self.save(buddy, entry, thinking)

        return apply

    def save(self, buddy: BuddyConfig, entry: Any, thinking: Any) -> None:
        """Write the confirmed choice; it applies to the Buddy's next answer."""
        try:
            saved = set_buddy_model(
                buddy.name,
                None if entry is None else entry.id,
                None if thinking is None else thinking.value,
                entries=tuple(self._app._entries),
            )
        except SnowError as err:
            self._app._writer.post_line(err.message, "error")
            return
        self._app._restore_buddies()
        if entry is None:
            note = f"✦ {saved.name} follows the current chat model."
        else:
            level = f" (thinking: {intensity_label(thinking)})" if thinking is not None else ""
            note = f"✦ {saved.name} now answers with {entry.id}{level}."
        self._app._writer.post_line(note, "note")
