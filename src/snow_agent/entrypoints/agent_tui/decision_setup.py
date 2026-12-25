"""Select a decision model without modifying chat settings.

The provider page opens at once on the bundled providers; the models.dev
decision directory joins it in the background, first from its cache and then
from the loader, so an offline machine still lists what it has seen. A host
that publishes no decision models of its own has its listed models verified
with one minimal question before they are offered.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, Static
from textual.worker import Worker

from ...core import agent_decisions as decisions
from ...core.agent_models import ModelEntry
from ...core.decision_catalog import read_cached_decision_catalog
from ...core.errors import SnowError
from .inline_card import MaskedKeyInput, PickerList, PickerOption

_SELECT_HINTS = "↑/↓ select · enter save · esc / ctrl+c back"
#: Failures whose structured message already tells the user what to do.
_EXPLAINED = (
    "model_auth_failed",
    "model_quota_exhausted",
    "model_rate_limited",
    "decision_key_unavailable",
    "decision_endpoint_unavailable",
)


def _default_decision_catalog_loader() -> Any:
    """Load the decision directory; runs inside a thread worker."""
    from ...core.decision_catalog import load_decision_catalog

    return load_decision_catalog()


@dataclass(frozen=True)
class DecisionOutcome:
    model_id: str


class DecisionSetupFlow(Vertical):
    def __init__(
        self,
        entries: tuple[ModelEntry, ...],
        completed: Callable[[DecisionOutcome | None], None],
        catalog_loader: Callable[[], Any] = _default_decision_catalog_loader,
    ) -> None:
        super().__init__()
        self._entries = entries
        self._completed = completed
        self._catalog_loader = catalog_loader
        self._title = Static("", classes="stage-title", markup=False)
        self._detail = Static("", id="decision-detail", classes="hint", markup=False)
        self._count = Static("", classes="hint", markup=False)
        self._options = PickerList(id="decision-options", counter=self._count, noun="providers")
        self._key = MaskedKeyInput(placeholder="API key", id="decision-key")
        self._key.display = False
        self._status = Static("", id="decision-status", markup=False)
        self._hints = Static("", classes="connect-hints", markup=False)
        self._current: decisions.DecisionModel | None = None
        self._provider = ""
        self._saved_key: decisions.DecisionKey | None = None
        self._choices: list[decisions.DecisionModel] = []
        #: Index in ``_choices`` of the model that answered verification.
        self._verified: int | None = None
        self._listing: Worker | None = None
        #: The bundled providers render at once; directory providers join
        #: once the directory arrives.
        self._providers = dict(decisions.BUNDLED_PROVIDERS)
        self._catalog: Any = None
        self._directory_unavailable = False
        self._catalog_token = 0
        self._catalog_started = False
        self._finished = False
        self.saving = False

    def compose(self) -> ComposeResult:
        with Vertical(id="decision-body"):
            yield self._title
            yield self._detail
            yield self._key
            yield self._options
            yield self._count
            yield self._status
        yield self._hints

    def on_unmount(self) -> None:
        self._finished = True
        self._catalog_token += 1

    def activate(self) -> None:
        self._load_catalog()
        if not self._provider and not self._options.option_count:
            self._show_providers()
        self.screen.set_focus(self._key if self._key.display else self._options)

    # ---- directory -------------------------------------------------------

    def _load_catalog(self) -> None:
        if self._catalog_started:
            return
        self._catalog_started = True
        self._catalog_token += 1
        self._catalog_worker(self._catalog_token)

    @work(thread=True, exclusive=True, group="decision-catalog")
    def _catalog_worker(self, token: int) -> None:
        """Publish the cached directory at once, then whatever the loader returns."""
        cached = read_cached_decision_catalog()
        if cached is not None:
            self._deliver(token, cached)
        try:
            catalog = self._catalog_loader()
        except Exception:  # noqa: BLE001 - the directory only refines the provider page
            self._deliver(token, None)
            return
        self._deliver(token, catalog)

    def _deliver(self, token: int, catalog: Any) -> None:
        """Hand a directory (``None`` meaning unavailable) to the UI thread.

        Merging it with the bundled providers reads the chat catalog cache,
        so it happens here, off the UI thread.
        """
        providers = decisions.decision_providers(catalog) if catalog is not None else None
        try:
            self.app.call_from_thread(self._catalog_delivered, token, catalog, providers)
        except Exception:  # noqa: BLE001 - the app may already be gone
            pass

    def _catalog_delivered(self, token: int, catalog: Any, providers: Any) -> None:
        if self._finished or token != self._catalog_token:
            return
        if catalog is None:
            self._directory_unavailable = True
        else:
            self._directory_unavailable = False
            self._catalog = catalog
            self._providers = providers
        if self._at_providers():
            # A configured provider that just became selectable is where the
            # user most likely wants to go; otherwise keep the highlighted row.
            current = self._current.provider if self._current is not None else ""
            selected = current if current in self._providers else self._highlighted_id()
            self._show_providers(selected_id=selected)

    def _at_providers(self) -> bool:
        return not self._provider and not self._choices and self._options.display

    def _highlighted_id(self) -> str | None:
        index = self._options.highlighted
        option = self._options.get_option_at_index(index) if index is not None else None
        return option.id if option is not None else None

    # ---- providers -------------------------------------------------------

    def _show_providers(self, selected_id: str | None = None) -> None:
        self._title.update("Select a decision model provider")
        try:
            self._current = decisions.load_decision_model()
            current = self._current.id if self._current else "Not configured"
        except SnowError:
            current = "Unavailable · select a provider to reconfigure"
        if self._directory_unavailable:
            current += (
                " · directory refresh failed, showing the cached directory"
                if self._catalog is not None
                else " · directory unavailable, built-in providers only"
            )
        self._detail.update(f"Current: {current}")
        self._hints.update("↑/↓ select · enter continue · esc / ctrl+c cancel")
        self._options.noun = "providers"
        self._options.display = self._count.display = True
        self._key.display = False
        selected = selected_id or self._provider
        if not selected and self._current is not None:
            selected = self._current.provider
        ids = list(self._providers)
        rows = [
            PickerOption(provider.name, id=provider_id)
            for provider_id, provider in self._providers.items()
        ]
        self._options.set_rows(rows, selected=ids.index(selected) if selected in ids else None)
        self._provider = ""
        self._saved_key = None

    def _show_key(self) -> None:
        provider = self._providers[self._provider]
        self._title.update(f"Decision model · {provider.name}")
        self._choices = []
        self._verified = None
        self._options.display = self._count.display = False
        self._key.display = True
        self._key.value = ""
        hint = "Enter the API key."
        if provider.env:
            hint = f"Enter the API key ({', '.join(provider.env)})."
        if self._current and self._current.provider == self._provider:
            self._saved_key = self._current.key
            hint = "Leave blank to use the saved key, or enter a new one."
        else:
            matches = [entry for entry in self._entries if provider.accepts(entry)]
            first = (matches[0].api_key, matches[0].api_key_path) if matches else None
            if matches and all((e.api_key, e.api_key_path) == first for e in matches):
                self._saved_key = decisions.DecisionKey(key_from=matches[0].id)
                hint = f"Leave blank to use the key from {matches[0].id}, or enter a new one."
        self._detail.update(hint)
        self._hints.update("enter list decision models · esc / ctrl+c back")
        self.screen.set_focus(self._key)

    # ---- key and models --------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._listing or not self._key.display:
            return
        value = self._key.value.strip()
        key = decisions.DecisionKey(api_key=value) if value else self._saved_key
        if key is None:
            self._status.update("Enter an API key to list decision models.")
            return
        self._key.disabled = True
        self._status.update("Loading decision models…")
        self._listing = self.run_worker(self._discover(key), group="decision-list")

    async def _discover(self, key: decisions.DecisionKey) -> None:
        try:
            found = await decisions.discover_decisions(
                self._provider_record(), key, self._entries, catalog=self._catalog
            )
        except SnowError as err:
            self._status.update(err.message)
        except Exception:
            self._status.update("Could not load decision models. Check the key and try again.")
        else:
            choices = list(found.models)
            if not choices:
                self._status.update("No supported decision models available for this key.")
            else:
                self._choices = choices
                self._verified = found.verified
                self._key.value = ""
                self._key.display = False
                self._status.update("")
                self._detail.update("Select a decision model")
                self._options.display = self._count.display = True
                self._options.noun = "models"
                current_id = self._current.id if self._current is not None else ""
                current = next((i for i, c in enumerate(choices) if c.id == current_id), None)
                self._options.set_rows(
                    [PickerOption(c.model, id=c.model) for c in choices],
                    selected=current if current is not None else self._verified,
                )
                self._hints.update(_SELECT_HINTS)
        if self._listing is not None:
            self._listing = None
            self._key.disabled = False
            if self.display:
                self.activate()

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        if self.saving or self._key.display or not event.option.id:
            return
        self._status.update("")
        if not self._provider:
            self._provider = event.option.id
            self._show_key()
            return
        self.saving = True
        self.run_worker(self._save(self._choices[event.option_index]), group="decision-save")

    def _provider_record(self) -> decisions.DecisionProvider:
        return self._providers[self._provider]

    async def _save(self, choice: decisions.DecisionModel) -> None:
        """Verify a choice that has not answered yet, then save it."""
        if self._verified != self._choices.index(choice) and not await self._check(choice):
            return
        self._hints.update("Saving decision model…")
        try:
            await asyncio.to_thread(decisions.save_decision_model, choice)
        except Exception:
            self._status.update("Cannot save decision model. Check configuration permissions.")
            self.saving = False
            self._hints.update(_SELECT_HINTS)
        else:
            self._completed(DecisionOutcome(choice.id))

    async def _check(self, choice: decisions.DecisionModel) -> bool:
        """One minimal question; a failure explains itself and releases the list."""
        self._hints.update("Checking the decision model…")
        silent = "This model did not answer for the key. Try another model."
        try:
            provider = self._provider_record()
            await decisions.verify_decision(choice, self._entries, provider=provider)
        except SnowError as err:
            self._status.update(err.message if err.code in _EXPLAINED else silent)
        except Exception:
            self._status.update(silent)
        else:
            self._verified = self._choices.index(choice)
            return True
        self.saving = False
        self._hints.update(_SELECT_HINTS)
        return False

    def go_back_or_cancel(self) -> None:
        if self.saving:
            return
        self._status.update("")
        if self._listing:
            self._listing.cancel()
            self._listing = None
            self._key.disabled = False
            self.screen.set_focus(self._key)
        elif self._choices:
            self._show_key()
        elif self._provider:
            self._key.value = ""
            self._show_providers()
            self.screen.set_focus(self._options)
        else:
            self._completed(None)
