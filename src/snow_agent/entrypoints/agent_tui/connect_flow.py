"""``/connect``: add a model provider from inside the chat.

The guided provider wizard (the first-run flow, as an inline modal) targets
the models.yaml this session actually loaded; on save the flow reloads the
document and replaces the picker's entry list. The active session keeps its
model and conversation until the user switches via ``/model``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core.errors import SnowError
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
        if not isinstance(result, Path):
            return  # cancelled or backed out: session and config untouched
        self._absorb_saved_config(result)

    def _absorb_saved_config(self, path: Path) -> None:
        """Refresh the session after /connect saved a provider.

        Reloads the saved document (re-validated by the normal parser) and
        replaces the picker's entry list. The active session keeps the
        current model and conversation until the user switches via /model.
        """
        from ...core.agent_models import load_models_config

        try:
            config = load_models_config(path)
        except SnowError as err:
            self._app._writer.post_line(
                f"/connect: saved {path.name} but it failed to reload"
                f" ({err.code}); restart snow-agent to pick it up.",
                "error",
            )
            return
        before = {entry.id for entry in self._app._entries}
        self._app._entries = tuple(config.entries)
        added = [entry.id for entry in config.entries if entry.id not in before]
        if added:
            listed = ", ".join(added[:4]) + ("…" if len(added) > 4 else "")
            note = (
                f"Saved {listed} to {path.name} · Use /model to switch"
            )
        else:
            note = (
                f"Updated {path.name} ({len(config.entries)} models) · Use /model to switch"
            )
        self._app._writer.post_line(note, "note")
