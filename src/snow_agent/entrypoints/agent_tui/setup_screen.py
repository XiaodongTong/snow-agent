"""The guided provider setup as a bounded inline modal over the chat.

``ProviderSetupScreen`` mounts the shared ``ProviderSetupFlow`` (see
``provider_setup``) and dismisses with the run's ``SetupOutcome`` (saved
models.yaml path, chosen model and thinking intensity).
``_setup_flow_css`` is the wizard stylesheet both hosts mount — this modal
and the first-run ``ProviderSetupApp`` in ``setup_app``. No Textual App is
declared here, so command flows such as ``connect_flow`` may push the modal.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen

from .inline_card import CARD_CSS
from .provider_setup import (
    ProviderSetupFlow,
    SetupOutcome,
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)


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
        height: auto;
    }}
    .wizard-title {{
        color: $text-muted;
    }}
    .wizard-brand {{
        margin-bottom: 1;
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
    #setup-exit-status {{
        height: auto;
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
    {host} Button {{
        margin-top: 1;
        margin-right: 1;
    }}
    """


class ProviderSetupScreen(ModalScreen[SetupOutcome | None]):
    """The guided setup pushed as a bounded inline modal over the chat.

    Dismisses with the run's ``SetupOutcome``, or ``None`` when the user
    cancels from the first step. Esc and ctrl+c share the same back action.
    """

    SCOPED_CSS = False
    CSS = (
        _setup_flow_css("ProviderSetupScreen")
        + CARD_CSS
        + """
    ProviderSetupScreen > ProviderSetupFlow {
        max-height: 100vh;
        overflow-y: auto;
    }
    ProviderSetupScreen #setup {
        height: auto;
        padding: 0;
        scrollbar-size: 0 0;
    }
    ProviderSetupScreen Input {
        background: transparent;
        padding: 0;
    }
    """
    )

    BINDINGS = [
        Binding("escape", "wizard_back", "Back or cancel", show=True),
    ]

    def __init__(
        self,
        *,
        config_path: Path,
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        saver: Callable[..., Any] = _default_provider_saver,
    ) -> None:
        super().__init__(classes="inline-modal")
        self._flow = ProviderSetupFlow(
            config_path=config_path,
            title="Add a model provider",
            completed=self.dismiss,
            catalog_loader=catalog_loader,
            model_lister=model_lister,
            saver=saver,
            in_chat=True,
        )

    def compose(self) -> ComposeResult:
        self._flow.add_class("inline-card")
        yield self._flow

    def action_wizard_back(self) -> None:
        self._flow.go_back_or_cancel()
