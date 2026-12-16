"""The guided first-run provider setup, hosted as the whole application.

With no usable models.yaml, ``tui.launch`` opens this app before the chat
starts. It mounts the same ``ProviderSetupFlow`` as the in-chat modal in
``setup_screen``; saving sets ``result`` to the written path and exits.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding

from .palette import SNOW_INLINE_THEME_NAME, build_textual_inline_theme
from .provider_setup import (
    ProviderSetupFlow,
    SetupOutcome,
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
from .setup_screen import _setup_flow_css
from .terminal import EofAwareLinuxDriver


class ProviderSetupApp(App[None]):
    """Guided first-run provider setup, hosted as the whole application.

    First run only: with no usable models.yaml, ``launch`` opens this
    app before the chat starts. Saving sets ``result`` to the written
    path and exits; quitting without saving keeps ``result`` ``None``
    and the caller treats it as cancelled (exit code 0).
    """

    ENABLE_COMMAND_PALETTE = False

    def get_driver_class(self) -> type:
        # Same end-of-input exit and IME/Kitty handling as the chat screen.
        if sys.platform == "win32":
            return super().get_driver_class()
        return EofAwareLinuxDriver

    CSS = _setup_flow_css("ProviderSetupApp")

    BINDINGS = [
        Binding("ctrl+c", "quit_setup", "Quit", show=True, priority=True),
        Binding("escape", "wizard_back", "Back", show=True),
    ]

    def __init__(
        self,
        *,
        config_path: Path,
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        saver: Callable[..., Any] = _default_provider_saver,
    ) -> None:
        super().__init__()
        self.register_theme(build_textual_inline_theme())
        self.theme = SNOW_INLINE_THEME_NAME
        self._flow = ProviderSetupFlow(
            config_path=config_path,
            title="Snow Agent setup",
            completed=self._setup_complete,
            catalog_loader=catalog_loader,
            model_lister=model_lister,
            saver=saver,
        )
        #: The saved models.yaml path after a successful save.
        self.result: Path | None = None

    def compose(self) -> ComposeResult:
        yield self._flow

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "wizard_back":
            return self._flow.can_go_back
        return super().check_action(action, parameters)

    def action_wizard_back(self) -> None:
        self._flow.go_back()

    def action_quit_setup(self) -> None:
        self._flow.action_quit_setup()

    def _setup_complete(self, outcome: SetupOutcome | None) -> None:
        self.result = outcome.path if outcome is not None else None
        self.exit()
