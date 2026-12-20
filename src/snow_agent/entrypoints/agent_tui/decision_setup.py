"""Select an authenticated decision model without modifying chat settings."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, Static
from textual.worker import Worker

from ...core import agent_decisions as decisions
from ...core.agent_models import ModelEntry
from ...core.errors import SnowError
from .inline_card import MaskedKeyInput, PickerList, PickerOption


@dataclass(frozen=True)
class DecisionOutcome:
    model_id: str


class DecisionSetupFlow(Vertical):
    def __init__(
        self, entries: tuple[ModelEntry, ...], completed: Callable[[DecisionOutcome | None], None],
    ) -> None:
        super().__init__()
        self._entries = entries
        self._completed = completed
        self._title = Static("", classes="stage-title", markup=False)
        self._detail = Static("", classes="hint", markup=False)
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
        self._listing: Worker | None = None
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

    def activate(self) -> None:
        if not self._provider and not self._options.option_count:
            self._show_providers()
        self.screen.set_focus(self._key if self._key.display else self._options)

    def _show_providers(self) -> None:
        self._title.update("Select a decision model provider")
        try:
            self._current = decisions.load_decision_model()
            current = self._current.id if self._current else "Not configured"
        except SnowError:
            current = "Unavailable · select a provider to reconfigure"
        self._detail.update(f"Current: {current}")
        self._hints.update("↑/↓ select · enter continue · esc / ctrl+c cancel")
        self._options.noun = "providers"
        self._options.display = self._count.display = True
        self._key.display = False
        providers = decisions.PROVIDERS
        selected = self._provider or (self._current.provider if self._current else "")
        self._options.set_rows(
            [PickerOption(p.name, id=k) for k, p in providers.items()],
            selected=list(providers).index(selected) if selected else None,
        )
        self._provider = ""
        self._saved_key = None

    def _show_key(self) -> None:
        provider = decisions.PROVIDERS[self._provider]
        self._title.update(f"Decision model · {provider.name}")
        self._choices = []
        self._options.display = self._count.display = False
        self._key.display = True
        self._key.value = ""
        hint = "Enter the API key."
        if self._current and self._current.provider == self._provider:
            self._saved_key = self._current.key
            hint = "Leave blank to use the saved key, or enter a new one."
        else:
            matches = [entry for entry in self._entries if provider.accepts(entry)]
            if matches and all(
                (e.api_key, e.api_key_path) == (matches[0].api_key, matches[0].api_key_path)
                for e in matches
            ):
                self._saved_key = decisions.DecisionKey(key_from=matches[0].id)
                hint = f"Leave blank to use the key from {matches[0].id}, or enter a new one."
        self._detail.update(hint)
        self._hints.update("enter list decision models · esc / ctrl+c back")
        self.screen.set_focus(self._key)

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
            choices = await decisions.discover_decisions(self._provider, key, self._entries)
        except SnowError as err:
            self._status.update(err.message)
        except Exception:
            self._status.update("Could not load decision models. Check the key and try again.")
        else:
            if not choices:
                self._status.update("No supported decision models available for this key.")
            else:
                self._choices = choices
                self._key.value = ""
                self._key.display = False
                self._status.update("")
                self._detail.update("Select a decision model")
                self._options.display = self._count.display = True
                self._options.noun = "models"
                self._options.set_rows(
                    [PickerOption(c.model, id=c.model) for c in choices],
                    selected=next((i for i, c in enumerate(choices)
                                   if self._current and c.id == self._current.id), None),
                )
                self._hints.update("↑/↓ select · enter save · esc / ctrl+c back")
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
        self._hints.update("Saving decision model…")
        self.run_worker(self._save(self._choices[event.option_index]), group="decision-save")

    async def _save(self, choice: decisions.DecisionModel) -> None:
        try:
            await asyncio.to_thread(decisions.save_decision_model, choice)
        except Exception:
            self._status.update("Cannot save decision model. Check configuration permissions.")
            self.saving = False
            self._hints.update("↑/↓ select · enter save · esc / ctrl+c back")
        else:
            self._completed(DecisionOutcome(choice.id))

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
