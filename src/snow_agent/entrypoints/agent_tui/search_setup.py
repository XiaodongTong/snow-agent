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

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, Static

from .inline_card import InlineCardScreen
from .presentation import SEPARATOR, detail_rows, muted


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


def format_search_listing(result: dict[str, Any]) -> list[Text]:
    """Describe search provider state without accessing credentials."""
    providers = []
    for item in result["providers"]:
        state = "Configured" if item["configured"] else "Not configured"
        details = [state]
        if item["default"]:
            details.append("Default")
        providers.append((f"{item['name']} ({item['id']})", SEPARATOR.join(details)))
    providers.extend(
        (item["id"], "Configured · Unsupported by this build")
        for item in result.get("unrecognized") or []
    )
    return [
        *detail_rows(
            [
                ("Config", str(result["config_path"])),
                ("Default", result.get("default_provider") or "None configured"),
                *providers,
            ]
        ),
        muted("/search add ID · /search default ID · /search remove ID"),
    ]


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


class SearchKeyScreen(InlineCardScreen):
    """Masked inline entry for one search provider's API key.

    Dismisses with the typed key on enter, or ``None`` on escape. The value
    lives only in the password input until then and is cleared from it on
    both exits; nothing here prints it.
    """

    CSS = (
        InlineCardScreen.CSS
        + """
    #search-key-status {
        height: auto;
        color: $error;
    }
    """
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
        super().__init__(cancel_exit_window)
        self._provider_id = provider_id
        self._provider_name = provider_name
        self._key_url = key_url

    def compose(self) -> ComposeResult:
        with Vertical(id="search-key", classes="inline-card"):
            yield Static(
                f"Search provider · {self._provider_name} ({self._provider_id})",
                classes="card-title",
                markup=False,
            )
            yield Static(
                f"Get a key at {self._key_url}" if self._key_url else "Enter the API key.",
                classes="card-hint",
                markup=False,
            )
            yield Input(
                password=True, placeholder="API key", id="search-key-input", classes="card-field"
            )
            yield Static("", id="search-key-status", markup=False)
            yield Static("enter save · esc cancel", classes="card-hint", markup=False)
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(self.query_one("#search-key-input", Input).focus)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search-key-input":
            return
        self._cancel_exit_window()
        key = event.input.value.strip()
        if not key:
            self.query_one("#search-key-status", Static).update("Enter the API key before saving.")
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
