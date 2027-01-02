"""Web Search configuration pane for /connect. Only public status leaves the pane."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, Static

from ...core.errors import SnowError
from .inline_card import MaskedKeyInput, PickerList, PickerOption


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


@dataclass(frozen=True)
class SearchServices:
    list_providers: Callable[[], dict[str, Any]] = _default_search_lister
    add: Callable[[str, str], dict[str, Any]] = _default_search_adder
    set_default: Callable[[str], dict[str, Any]] = _default_search_default_setter
    remove: Callable[[str], dict[str, Any]] = _default_search_remover


@dataclass(frozen=True)
class SearchOutcome:
    message: str


class SearchSetupFlow(Vertical):
    """Load metadata on demand and edit one provider without leaving the screen."""

    def __init__(
        self, services: SearchServices, completed: Callable[[SearchOutcome | None], None]
    ) -> None:
        super().__init__()
        self._services = services
        self._completed = completed
        self._providers: list[dict[str, Any]] = []
        self._editing_provider_id: str | None = None
        self.saving = False
        self._count = Static("", classes="hint", markup=False)
        self._options = PickerList(
            id="search-provider-options", counter=self._count, noun="providers"
        )
        self._key = MaskedKeyInput(placeholder="API key", id="search-key-input")
        self._key.select_on_focus = False
        self._key.display = False
        self._title = Static("Select a search provider", classes="stage-title", markup=False)
        self._detail = Static("", classes="hint", markup=False)
        self._status = Static("", id="search-key-status", markup=False)
        self._hints = Static("", classes="connect-hints", markup=False)

    def compose(self) -> ComposeResult:
        with Vertical(id="search-body"):
            yield self._title
            yield self._detail
            yield self._key
            yield self._options
            yield self._count
            yield self._status
        yield self._hints

    @property
    def _selected(self) -> dict[str, Any] | None:
        index = self._options.highlighted
        return self._providers[index] if index is not None else None

    def activate(self) -> None:
        if not self._providers:
            self._status.update("")
            try:
                self._providers = self._services.list_providers()["providers"]
            except SnowError as err:
                self._show_error(err)
            rows = []
            for provider in self._providers:
                state = "Configured" if provider["configured"] else "Not configured"
                if provider["default"]:
                    state += " · Default"
                rows.append(
                    PickerOption(provider["name"], id=provider["id"], details=((state, 20),))
                )
            self._options.set_rows(rows, empty="No providers available")
        self._update_hints()
        self.screen.set_focus(self._key if self._key.display else self._options)

    def _update_hints(self) -> None:
        if self._key.display:
            self._hints.update("enter save · esc / ctrl+c back")
            return
        provider = self._selected
        actions = "↑/↓ select · enter add or replace key"
        if provider and provider["configured"]:
            if not provider["default"]:
                actions += " · d make default"
            actions += " · ctrl+x remove"
        self._hints.update(f"{actions} · esc / ctrl+c cancel")
        self._detail.update("WebSearch uses the default first and falls back on service errors.")

    def on_option_list_option_highlighted(self) -> None:
        self._update_hints()

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        if self.saving or self._key.display:
            return
        provider = self._providers[event.option_index]
        self._editing_provider_id = provider["id"]
        self._status.update("")
        self._options.display = self._count.display = False
        self._title.update(f"Search provider · {provider['name']} ({provider['id']})")
        url = provider.get("doc_url")
        self._detail.update(f"Get a key at {url}" if url else "Enter the API key.")
        self._key.display = True
        self._update_hints()
        self.screen.set_focus(self._key)

    def go_back_or_cancel(self) -> None:
        if self.saving:
            return
        if not self._key.display:
            self._completed(None)
            return
        self._editing_provider_id = None
        self._key.value = ""
        self._key.display = False
        self._status.update("")
        self._title.update("Select a search provider")
        self._options.display = self._count.display = True
        self._update_hints()
        self.screen.set_focus(self._options)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        provider_id = self._editing_provider_id
        if self.saving or provider_id is None:
            return
        key = self._key.value.strip()
        if not key:
            self._status.update("Enter the API key before saving.")
            return
        self._key.value = ""
        self._save(lambda: self._services.add(provider_id, key))

    def on_key(self, event: events.Key) -> None:
        if self.saving or self._key.display or event.key not in ("d", "ctrl+x"):
            return
        event.stop()
        event.prevent_default()
        provider = self._selected
        if not provider or not provider["configured"]:
            self._status.update("Add a key for this provider first.")
            return
        provider_id = provider["id"]
        if event.key == "ctrl+x":
            self._save(lambda: self._services.remove(provider_id))
        elif not provider["default"]:
            self._save(lambda: self._services.set_default(provider_id))

    def _show_error(self, err: SnowError) -> None:
        steps = " ".join(err.next_steps or ())
        self._status.update(f"error[{err.code}]: {err.message}" + (f"\n{steps}" if steps else ""))

    def _save(self, operation: Callable[[], dict[str, Any]]) -> None:
        self.saving = True
        self._status.update("")
        self._hints.update("Saving configuration…")

        async def save() -> None:
            try:
                result = await asyncio.to_thread(operation)
            except SnowError as err:
                self._show_error(err)
            except Exception:  # A failed write must not expose the credential or end chat.
                self._status.update("Saving failed. Retry or use 'snow-agent agent search'.")
            else:
                self._completed(SearchOutcome(_saved_message(result)))
                return
            self.saving = False
            self._update_hints()

        self.run_worker(save(), group="search-save")


def _saved_message(result: dict[str, Any]) -> str:
    default = result.get("default_provider")
    if "removed" in result:
        tail = f"the default is now {default}" if default else "no search provider is configured"
        return f"Removed search provider {result['removed']!r}; {tail}."
    if "provider" in result:
        provider = result["provider"]
        note = "; it is the default" if default == provider["id"] else ""
        return (
            f"Saved the {provider['name']} search credential{note}; WebSearch uses it from now on."
        )
    return f"Default search provider: {default}."
