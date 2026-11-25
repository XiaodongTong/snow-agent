"""First-run and in-chat hosts for the shared provider setup flow."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Footer

from .provider_setup import (
    ProviderSetupFlow,
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
from .terminal import EofAwareLinuxDriver


def _setup_flow_css(host: str) -> str:
    """The guided-setup stylesheet, scoped to one host class.

    Both hosts mount the same widget ids; only the type-scoped rules need
    the host's class name, and keeping them scoped stops the styles from
    leaking into the surrounding chat widgets when the flow is hosted as a
    modal screen.
    """
    return f"""
    #setup {{
        padding: 1 2;
        height: 1fr;
        overflow-y: auto;
    }}
    #setup-body {{
        height: 1fr;
    }}
    .wizard-title {{
        color: $text-muted;
    }}
    .stage-title {{
        color: $accent;
        text-style: bold;
    }}
    .hint {{
        color: $text-muted;
    }}
    .status {{
        color: $secondary;
        margin-top: 1;
    }}
    #provider-status {{
        color: $text-muted;
    }}
    #setup-exit-status {{
        height: 1;
        padding: 0 2;
        color: $warning;
        display: none;
    }}
    {host} Input {{
        border: none;
        background: $panel;
        padding: 0 1;
        height: 1;
        margin-top: 1;
    }}
    {host} Select {{
        margin-top: 1;
    }}
    {host} OptionList {{
        height: 1fr;
        min-height: 4;
        max-height: 16;
        border: none;
        background: $panel 40%;
        margin-top: 1;
    }}
    {host} OptionList > .option-list--option-highlighted {{
        color: $block-cursor-foreground;
        background: $block-cursor-background;
        text-style: $block-cursor-text-style;
    }}
    {host} Button {{
        margin-top: 1;
        margin-right: 1;
    }}
    """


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
        self._flow = ProviderSetupFlow(
            config_path=config_path,
            title="Welcome to the snow-agent assistant.",
            completed=self._setup_complete,
            catalog_loader=catalog_loader,
            model_lister=model_lister,
            saver=saver,
        )
        #: The saved models.yaml path after a successful save.
        self.result: Path | None = None

    def compose(self) -> ComposeResult:
        yield self._flow
        yield Footer()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "wizard_back":
            return self._flow.can_go_back
        return super().check_action(action, parameters)

    def action_wizard_back(self) -> None:
        self._flow.go_back()

    def action_quit_setup(self) -> None:
        self._flow.action_quit_setup()

    def _setup_complete(self, path: Path | None) -> None:
        self.result = path
        self.exit()


class ProviderSetupScreen(ModalScreen[Path | None]):
    """The guided setup pushed as a bounded inline modal over the chat.

    The inline chat has no full-screen layer: this modal is a fixed-height
    (18 rows) region-wide popup whose ``#setup`` body scrolls internally
    without a visible scrollbar, capped by the terminal height as usual.

    Dismisses with the saved models.yaml path, or ``None`` when the user
    quits (two ctrl+c presses) or backs out after an error: in both
    cases the chat session, the conversation and the existing
    configuration stay untouched. ctrl+c is routed here by the host
    chat app, which keeps its own exit-window contract for the other
    modal screens; the API key input is masked and its value lives only
    in the flow's in-memory draft until it is written into models.yaml.
    """

    CSS = (
        """
    ProviderSetupScreen {
        height: 18;
        width: 100%;
        border: none;
        padding: 0;
        background: $surface;
        scrollbar-size: 0 0;
    }
    ProviderSetupScreen #setup {
        padding: 0 1;
        scrollbar-size: 0 0;
    }
    """
        + _setup_flow_css("ProviderSetupScreen")
    )

    BINDINGS = [
        Binding("ctrl+c", "quit_setup", "Cancel", show=True, priority=True),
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
        self._flow = ProviderSetupFlow(
            config_path=config_path,
            title="Add a model provider",
            completed=self.dismiss,
            catalog_loader=catalog_loader,
            model_lister=model_lister,
            saver=saver,
        )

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

    def handle_setup_ctrl_c(self) -> None:
        self._flow.action_quit_setup()
