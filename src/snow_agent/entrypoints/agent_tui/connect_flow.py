"""Open /connect and apply the selected provider's result to the running chat."""

from __future__ import annotations

from typing import Any

from ...core.errors import SnowError
from .decision_setup import DecisionOutcome
from .provider_setup import SetupOutcome
from .search_setup import SearchOutcome
from .setup_screen import ProviderSetupScreen


class ConnectFlow:
    """The ``/connect`` and ``/decision-model`` commands: the wizard and its saved config."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def run(self, _argument: str) -> None:
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before configuring providers.", "note"
            )
            return
        self._app._input.set_draft("")
        self._app.push_screen(self._screen(), self._connect_flow_result)

    def run_decision(self, _argument: str) -> None:
        """/decision-model: the same wizard opened on its Decision model tab."""
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before configuring the decision model.", "note"
            )
            return
        self._app._input.set_draft("")
        self._app.push_screen(self._screen("Decision model"), self._connect_flow_result)

    def _screen(self, initial: str = "LLM") -> ProviderSetupScreen:
        return ProviderSetupScreen(
            config_path=self._app._config_path,
            catalog_loader=self._app._catalog_loader,
            model_lister=self._app._model_lister,
            saver=self._app._provider_saver,
            decision_catalog_loader=self._app._decision_catalog_loader,
            configured=frozenset(entry.provider for entry in self._app._entries),
            search=self._app._search_services,
            entries=tuple(self._app._entries),
            initial=initial,
        )

    def _connect_flow_result(self, result: Any) -> None:
        self._app._input.focus()
        if isinstance(result, SearchOutcome):
            self._app._writer.post_line(result.message, "note")
        elif isinstance(result, DecisionOutcome):
            self._app._writer.post_line(f"Decision model saved: {result.model_id}", "note")
        elif isinstance(result, SetupOutcome):
            self._absorb_saved_config(result)

    def _absorb_saved_config(self, outcome: SetupOutcome) -> None:
        """Switch the session to the wizard's choice after /connect saved.

        Reloads the saved document (re-validated by the normal parser),
        replaces the picker's entry list and applies the chosen model and
        thinking intensity to the running conversation (same session,
        history intact). A failed switch keeps the current model.
        """
        from ...core.agent_models import load_models_config

        try:
            config = load_models_config(outcome.path)
        except SnowError as err:
            self._app._writer.post_line(
                f"/connect: saved {outcome.path.name} but it failed to reload"
                f" ({err.code}); restart snow-agent to pick it up.",
                "error",
            )
            return
        self._app._entries = tuple(config.entries)
        self._app._chat.update_entries(self._app._entries)
        entry = next((item for item in config.entries if item.id == outcome.model_id), None)
        if entry is None:
            self._app._writer.post_line(
                f"Saved {outcome.model_id} to {outcome.path.name}.", "note"
            )
            return
        switched = self._app._model_flow.switch_entry(entry, outcome.thinking)
        if switched is False:
            self._app._writer.post_line(
                f"Saved {outcome.model_id} · already the current model", "note"
            )
