"""``/model``: pick a model and a thinking intensity, or switch by model id.

The flow reads the chat app's model entries and the conversation's current
model, opens the pickers and applies the confirmed selection (including the
remembered default). It owns no state of its own: the app routes the command
here and the pickers live in ``pickers.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from ...core.agent_session_store import ModelFavorites, SessionStore
from ...core.errors import SnowError
from .pickers import (
    _THINKING_CANCEL,
    ModelPickerScreen,
    ThinkingPickerScreen,
    thinking_picker_choices,
    thinking_preselect,
)


class ModelFlow:
    """The ``/model`` command: searchable picker, direct switch, entry switch."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def run(self, argument: str) -> None:
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before switching models.", "note"
            )
            return
        self._app._input.set_draft("")
        self._open_model_flow(argument or None)

    def _open_model_flow(self, argument: str | None) -> None:
        """/model [ID]: searchable picker, or direct switch by id."""
        if argument:
            entry = next((item for item in self._app._entries if item.id == argument), None)
            if entry is None:
                self._app._writer.post_line(
                    f"/model: no model id {argument!r}; run /model without"
                    " arguments to pick from the list.",
                    "error",
                )
                return
            self._push_thinking_flow(entry)
            return
        self._app.push_screen(
            self.picker(self._app.current_entry.id, self._app.current_thinking),
            self._model_flow_result,
        )

    def picker(
        self, current_id: str | None, current_thinking: Any, *, follow: str | None = None,
    ) -> ModelPickerScreen:
        """The model list over the chat's entries with Favorites and pinning wired.

        ``current_id`` and ``current_thinking`` mark and preselect the choice
        in use; ``follow`` adds the leading "follow the chat model" row that
        ``/model-buddy`` offers and that marks ``current_id is None``.
        """
        store = SessionStore()
        available = {entry.id for entry in self._app._entries}
        path = self._app._config_path
        try:
            favorites = store.model_favorites(path, available)
        except (OSError, sqlite3.Error, SnowError, ValueError):
            favorites = ModelFavorites()
            self._app._writer.post_line("Could not load Favorites.", "note")

        def set_pin(model_id: str, pinned: bool) -> tuple[str, ...]:
            try:
                return store.set_model_pin(path, available, model_id, pinned=pinned)
            except (OSError, sqlite3.Error, ValueError) as err:
                raise SnowError("model_pin_failed", "Could not save model favorites.") from err

        return ModelPickerScreen(
            self._model_groups(),
            current_id,
            current_thinking,
            self._app.cancel_exit_window,
            favorites=favorites,
            set_pin=set_pin,
            follow=follow,
        )

    def _model_flow_result(self, result: Any) -> None:
        if result is None:
            self._app._input.focus()
            return
        entry, thinking = result
        self.switch_entry(entry, thinking)
        self._app._input.focus()

    def _push_thinking_flow(self, entry: Any) -> None:
        """Open the thinking picker for ``entry`` and apply on confirm."""
        choices = thinking_picker_choices(entry.reasoning_options)
        if not choices:
            self.switch_entry(entry, None)
            self._app._input.focus()
            return
        self._app.push_screen(
            ThinkingPickerScreen(
                entry.id,
                choices,
                thinking_preselect(
                    entry, choices, self._app.current_thinking, self._app.current_entry.id,
                ),
                self._app.cancel_exit_window,
            ),
            self._thinking_flow_result(entry),
        )

    def _thinking_flow_result(self, entry: Any) -> Callable[[Any], None]:
        def _apply(choice: Any) -> None:
            if choice is _THINKING_CANCEL:
                return  # cancelled: nothing changes
            self.switch_entry(entry, choice)
            self._app._input.focus()

        return _apply

    def _model_groups(self) -> list[tuple[str, tuple[Any, ...]]]:
        from ...core.agent_models import group_by_provider

        return group_by_provider(self._app._entries)

    def switch_entry(self, entry: Any, thinking: Any) -> bool | None:
        """Apply a confirmed model selection to the current conversation.

        ``True`` when the session switched (the switch note is posted and
        the default remembered), ``False`` when nothing needed to change
        (already on that model and intensity), ``None`` when the switch
        failed (the failure line is posted here).
        """
        try:
            result = self._app._chat.switch_model_result(entry, thinking, remember_default=True)
        except SnowError as err:
            self._app._writer.post_line(
                f"Switch to {entry.id} failed ({err.code}); keeping {self._app.current_entry.id}.",
                "error",
            )
            return None
        except Exception:  # noqa: BLE001 - a broken switch keeps the session
            self._app._writer.post_line(
                f"Switch to {entry.id} failed; keeping {self._app.current_entry.id}.", "error"
            )
            return None
        if not result.changed:
            return False
        self._app._refresh_banner()
        if result.default_error is not None:
            self._app._writer.post_line(
                f"default model not saved ({result.default_error.code}).", "error"
            )
        elif result.default_saved:
            self._app._default_model_id = entry.id
        note = f"Switched to {entry.id}."
        if self._app.current_thinking is not None:
            note = f"Switched to {entry.id} ({self._app.current_thinking.label})."
        self._app._writer.post_line(note, "note")
        self._app._update_status_model()
        return True
