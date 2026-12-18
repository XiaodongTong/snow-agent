"""``/connect``: add a model provider from inside the chat.

The guided provider wizard (the first-run flow, as an inline modal) targets
the models.yaml this session actually loaded; on save the flow reloads the
document, replaces the picker's entry list and switches the running session
to the chosen model and thinking intensity.
"""

from __future__ import annotations

from typing import Any

from ...core.errors import SnowError
from .provider_setup import SetupOutcome
from .setup_screen import ProviderSetupScreen


class ConnectFlow:
    """The ``/connect`` command: the wizard modal and absorbing its saved config."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def run(self, _argument: str) -> None:
        if self._app.turn_running:
            self._app._writer.post_line(
                "Finish or cancel the current turn before adding a provider.", "note"
            )
            return
        self._app._input.set_draft("")
        self._open_connect_flow()

    def _open_connect_flow(self) -> None:
        """/connect: the guided provider wizard as a bounded inline modal.

        The wizard shares the first-run flow (same catalog, discovery and
        merge semantics) and targets the models.yaml this session actually
        loaded, so ``--config`` and the config-dir environment variable are
        honoured.
        """
        self._app.push_screen(
            ProviderSetupScreen(
                config_path=self._app._config_path,
                catalog_loader=self._app._catalog_loader,
                model_lister=self._app._model_lister,
                saver=self._app._provider_saver,
            ),
            self._connect_flow_result,
        )

    def _connect_flow_result(self, result: Any) -> None:
        self._app._input.focus()
        if not isinstance(result, SetupOutcome):
            return  # cancelled or backed out: session and config untouched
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
