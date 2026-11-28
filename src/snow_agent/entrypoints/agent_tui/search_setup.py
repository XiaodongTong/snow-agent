"""Search provider management for the chat: the masked key entry and its collaborators.

``/search`` in the chat lists the WebSearch providers, adds a credential,
sets the default and removes one. This module holds the parts that do not
need the chat app: the inline modal that reads a key behind a masked input,
the service calls (replaceable in tests) and the text formatting. The chat
app only routes the command and applies the result.

The key typed into :class:`SearchKeyScreen` lives in that input's value and
in the worker that saves it. It is never echoed, never written to the
transcript (so it never reaches the terminal scrollback) and never put in
the input history; the modal is the only place it is typed.
"""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from .pickers import _MODAL_INLINE_FRAME_CSS, _MODAL_SHARED_CSS


def _default_search_lister() -> dict[str, Any]:
    """List the connected search providers and their state (offline)."""
    from ...core import services

    return services.agent_search_list()


def _default_search_adder(provider_id: str, key: str) -> dict[str, Any]:
    """Store one provider's key (inline); runs inside a thread worker."""
    from ...core import services

    return services.agent_search_add(provider_id=provider_id, api_key_stdin=key)


def _default_search_default_setter(provider_id: str) -> dict[str, Any]:
    from ...core import services

    return services.agent_search_set_default(provider_id)


def _default_search_remover(provider_id: str) -> dict[str, Any]:
    from ...core import services

    return services.agent_search_remove(provider_id)


def format_search_listing(result: dict[str, Any]) -> str:
    """The ``/search`` listing as one transcript block (no key material)."""
    lines = [f"search providers ({result['config_path']}):"]
    for item in result["providers"]:
        state = "configured" if item["configured"] else "not configured"
        marker = "  [default]" if item["default"] else ""
        lines.append(f"  {item['id']:<10}{item['name']:<10}{state}{marker}")
    for item in result.get("unrecognized") or []:
        lines.append(
            f"  {item['id']:<10}{'':<10}configured, but not supported by this build"
        )
    default = result.get("default_provider")
    lines.append(f"default: {default}" if default else "default: (none configured)")
    lines.append("/search add ID · /search default ID · /search remove ID")
    return "\n".join(lines)


def parse_search_command(argument: str) -> tuple[str, str | None]:
    """Split the ``/search`` argument into ``(operation, provider id)``.

    The operation is ``list``, ``add``, ``default`` or ``remove``; the id is
    ``None`` for ``list`` and for an ``add`` / ``default`` / ``remove`` that
    names no provider.
    """
    words = argument.split()
    if not words:
        return "list", None
    operation = words[0].lower()
    if operation not in ("add", "default", "remove"):
        return "unknown", None
    return operation, (words[1] if len(words) > 1 else None)


class SearchKeyScreen(ModalScreen[str | None]):
    """Masked inline entry for one search provider's API key.

    Dismisses with the typed key on enter, or ``None`` on escape. The value
    lives only in the password input until then and is cleared from it on
    both exits; nothing here prints it.
    """

    CSS = (
        """
    SearchKeyScreen {
        align: center middle;
        background: $background 65%;
        scrollbar-size: 0 0;
    }
    #search-key {
    """
        + _MODAL_INLINE_FRAME_CSS
        + """\
        height: auto;
        max-height: 12;
        border-top: solid $accent;
        padding: 0 1;
    }
    #search-key-input {
        border: none;
        background: $panel;
        padding: 0 1;
        height: 1;
    }
    #search-key-status {
        height: auto;
        color: $error;
    }
    """
        + _MODAL_SHARED_CSS
    )

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        *,
        provider_id: str,
        provider_name: str,
        key_url: str,
        cancel_exit_window: Any,
    ) -> None:
        super().__init__()
        self._provider_id = provider_id
        self._provider_name = provider_name
        self._key_url = key_url
        self._cancel_exit_window = cancel_exit_window

    def compose(self) -> ComposeResult:
        with Vertical(id="search-key"):
            yield Static(
                f"Search provider · {self._provider_name} ({self._provider_id})",
                classes="picker-title",
                markup=False,
            )
            yield Static(
                f"Get a key at {self._key_url}" if self._key_url else "Enter the API key.",
                classes="picker-hint",
                markup=False,
            )
            yield Input(password=True, placeholder="API key", id="search-key-input")
            yield Static("", id="search-key-status", markup=False)
            yield Static("enter save · esc cancel", classes="picker-hint", markup=False)
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(self.query_one("#search-key-input", Input).focus)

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

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search-key-input":
            return
        self._cancel_exit_window()
        key = event.input.value.strip()
        if not key:
            self.query_one("#search-key-status", Static).update(
                "enter the API key before saving."
            )
            return
        # The key leaves only as the dismiss result: the input holds no copy.
        event.input.value = ""
        self.dismiss(key)

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        try:
            self.query_one("#search-key-input", Input).value = ""
        except Exception:  # noqa: BLE001 - teardown races
            pass
        self.dismiss(None)


__all__ = [
    "SearchKeyScreen",
    "_default_search_adder",
    "_default_search_default_setter",
    "_default_search_lister",
    "_default_search_remover",
    "format_search_listing",
    "parse_search_command",
]
