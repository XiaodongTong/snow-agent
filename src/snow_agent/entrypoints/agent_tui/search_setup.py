"""Search provider management for the chat: the masked key entry and its collaborators.

``/search`` in the chat lists the WebSearch providers, adds a credential,
sets the default and removes one. The inline modal that reads a key behind a
masked input, the service calls (replaceable in tests) and the text
formatting need no chat app; :class:`SearchCommands` is the command flow
that ties them together for the app, which only routes ``/search`` to it.

The key typed into :class:`SearchKeyScreen` lives in that input's value and
in the worker that saves it. It is never echoed, never written to the
transcript (so it never reaches the terminal scrollback) and never put in
the input history; the modal is the only place it is typed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, Static

from ...core.errors import SnowError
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


class SearchCommands:
    """The ``/search`` command: list, add, choose the default and remove."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def run(self, argument: str) -> None:
        """/search [add|default|remove ID]: list, add, choose and remove search providers."""
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before changing search providers.",
                "note",
            )
            return
        self._app._input.set_draft("")
        operation, provider_id = parse_search_command(argument)
        if operation == "list":
            self._search_list()
        elif operation == "unknown":
            unknown = argument.split()[0]
            self._app._writer.post_line(
                f"/search: unknown operation {unknown!r}; use /search,"
                " /search add ID, /search default ID or /search remove ID.",
                "error",
            )
        elif provider_id is None:
            self._app._writer.post_line(
                f"/search {operation}: name a provider id; /search lists them.", "error"
            )
        elif operation == "add":
            self._search_add(provider_id)
        elif operation == "default":
            self._search_set_default(provider_id)
        else:
            self._search_remove(provider_id)

    def _search_list(self) -> None:
        try:
            result = self._app._search_lister()
        except SnowError as err:
            self._app._writer.post_line(self._search_error_text(err), "error")
            return
        self._app._writer.post_result("Search providers", format_search_listing(result))

    def _search_add(self, provider_id: str) -> None:
        """/search add ID: read the key in the masked modal, then save it off the UI thread."""
        from ...core.search_providers import SEARCH_PROVIDERS

        provider = SEARCH_PROVIDERS.get(provider_id)
        if provider is None:
            self._app._writer.post_line(
                f"/search add: no search provider {provider_id!r}; supported:"
                f" {', '.join(SEARCH_PROVIDERS)}.",
                "error",
            )
            return
        self._app.push_screen(
            SearchKeyScreen(
                provider_id=provider.id,
                provider_name=provider.name,
                key_url=provider.key_url,
                cancel_exit_window=self._app.cancel_exit_window,
            ),
            self._search_key_entered(provider.id),
        )

    def _search_key_entered(self, provider_id: str) -> Callable[[str | None], None]:
        """The modal callback: save a typed key; nothing happens on cancel."""
        def _save(key: str | None) -> None:
            self._app._input.focus()
            if not key:
                return

            def job() -> None:
                try:
                    result = self._app._search_adder(provider_id, key)
                except SnowError as err:
                    self._app.call_from_thread(self._search_failed, err)
                except Exception:  # noqa: BLE001 - the chat must survive a failed save
                    self._app.call_from_thread(
                        self._search_failed,
                        SnowError(
                            "search_config_invalid",
                            "Saving the search provider failed unexpectedly.",
                            next_steps=("Retry, or run 'snow-agent agent search add'.",),
                        ),
                    )
                else:
                    self._app.call_from_thread(self._search_saved, result)

            self._app.run_worker(job, thread=True, exclusive=True, group="search-save")

        return _save

    def _search_saved(self, result: dict[str, Any]) -> None:
        """A credential was saved: note that WebSearch uses it from now on."""
        provider = result["provider"]
        default_note = (
            "; it is the default" if result.get("default_provider") == provider["id"] else ""
        )
        self._app._writer.post_line(
            f"Saved the {provider['name']} search credential{default_note};"
            " WebSearch uses it from now on.",
            "note",
        )

    def _search_failed(self, err: SnowError) -> None:
        self._app._writer.post_line(self._search_error_text(err, "/search add"), "error")

    def _search_set_default(self, provider_id: str) -> None:
        try:
            result = self._app._search_default_setter(provider_id)
        except SnowError as err:
            self._app._writer.post_line(self._search_error_text(err, "/search default"), "error")
            return
        self._app._writer.post_line(
            f"Default search provider: {result['default_provider']}.", "note"
        )

    def _search_remove(self, provider_id: str) -> None:
        try:
            result = self._app._search_remover(provider_id)
        except SnowError as err:
            self._app._writer.post_line(self._search_error_text(err, "/search remove"), "error")
            return
        default = result.get("default_provider")
        tail = (
            f"; the default is now {default}"
            if default
            else "; no search provider is configured"
        )
        self._app._writer.post_line(f"Removed search provider {result['removed']!r}{tail}.", "note")

    def _search_error_text(self, err: SnowError, command: str = "/search") -> str:
        steps = " ".join(err.next_steps or ())
        text = f"{command}: error[{err.code}]: {err.message}"
        return f"{text}\n  next: {steps}" if steps else text
