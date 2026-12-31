"""The full-viewport /connect screen and shared model wizard stylesheet."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from ...core.agent_models import ModelEntry
from .decision_setup import DecisionOutcome, DecisionSetupFlow, _default_decision_catalog_loader
from .inline_card import PickerList, inline_input_css
from .presentation import heading, muted
from .provider_setup import (
    ProviderSetupFlow,
    SetupOutcome,
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
from .search_setup import SearchOutcome, SearchServices, SearchSetupFlow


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
        overflow-y: auto;
    }}
    #setup-body PickerList, #search-body PickerList, #decision-body PickerList {{
        height: 1fr;
        min-height: 1;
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
    .field-label {{
        margin-top: 1;
    }}
    {inline_input_css(f"{host} Input", margin="1 0 0 0")}
    {host} #custom-id {{
        margin-top: 0;
    }}
    {host} Select {{
        margin-top: 0;
    }}
    {host} Select SelectCurrent {{
        border: none;
        border-bottom: solid $border-blurred;
        background: transparent;
        padding: 0;
        height: 2;
    }}
    {host} Select:focus SelectCurrent,
    {host} Select SelectCurrent:focus {{
        border-bottom: solid $accent;
    }}
    {host} Button {{
        margin-top: 1;
        margin-right: 1;
    }}
    """


class _ProviderTabs(Static, can_focus=True):
    """A focus stop for switching away from unfinished forms without losing drafts."""


class ProviderSetupScreen(ModalScreen[SetupOutcome | SearchOutcome | DecisionOutcome | None]):
    """Keep each provider type's current step mounted while switching tabs."""

    #: The tab labels in navigation order; ``initial`` names the one opened first.
    TABS = ("LLM", "Web Search", "Decision model")

    SCOPED_CSS = False
    CSS = _setup_flow_css("ProviderSetupScreen") + """
    ProviderSetupScreen {
        height: 100vh;
        background: ansi_default;
        overflow: hidden;
        padding: 0 1;
    }
    #connect-title {
        text-style: bold;
        margin-bottom: 1;
    }
    ProviderSetupScreen.short #connect-title {
        margin-bottom: 0;
    }
    #connect-navigation {
        layout: horizontal;
        height: auto;
        border-bottom: solid $border-blurred;
    }
    #connect-tabs {
        width: 1fr;
    }
    #connect-tabs:focus {
        text-style: underline;
    }
    #connect-switch-hint {
        width: auto;
        text-align: right;
        color: #60FDFF;
        text-style: none;
    }
    ProviderSetupScreen.narrow #connect-navigation {
        layout: vertical;
    }
    ProviderSetupScreen.narrow #connect-tabs,
    ProviderSetupScreen.narrow #connect-switch-hint {
        width: 100%;
    }
    ProviderSetupScreen #setup {
        padding: 0;
        scrollbar-size: 0 0;
    }
    ProviderSetupScreen #setup-title {
        display: none;
    }
    ProviderSetupScreen #setup-body, #search-body, #decision-body {
        height: 1fr;
        overflow-y: auto;
        scrollbar-size: 0 0;
    }
    #search-key-status, #decision-status {
        color: $error;
    }
    #search-provider-options {
        margin-top: 1;
    }
    #setup-key-hints, .connect-hints {
        color: $text-muted;
        border-top: solid $border-blurred;
        height: auto;
    }
    """

    BINDINGS = [
        Binding("escape", "wizard_back", "Back or cancel"),
        Binding("right", "switch_type(1)", "Next provider type", priority=True),
        Binding("left", "switch_type(-1)", "Previous provider type", priority=True),
    ]

    def __init__(
        self,
        *,
        config_path: Path,
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        saver: Callable[..., Any] = _default_provider_saver,
        decision_catalog_loader: Callable[[], Any] = _default_decision_catalog_loader,
        search: SearchServices | None = None,
        configured: frozenset[str] = frozenset(),
        entries: tuple[ModelEntry, ...] = (),
        initial: str = "LLM",
    ) -> None:
        super().__init__()
        models = ProviderSetupFlow(
            config_path=config_path,
            title="LLM",
            completed=self.dismiss,
            catalog_loader=catalog_loader,
            model_lister=model_lister,
            saver=saver,
            in_chat=True,
            configured=configured,
        )
        self._tabs = (
            ("LLM", models),
            ("Web Search", SearchSetupFlow(search or SearchServices(), self.dismiss)),
            (
                "Decision model",
                DecisionSetupFlow(entries, self.dismiss, catalog_loader=decision_catalog_loader),
            ),
        )
        self._active = self.TABS.index(initial)

    def _labels(self) -> Text:
        line = Text()
        for index, (label, _) in enumerate(self._tabs):
            if index:
                line.append("  ")
            if index == self._active:
                line.append_text(heading(f"[{label}]"))
            else:
                line.append_text(muted(f" {label} "))
        return line

    def compose(self) -> ComposeResult:
        yield Static("Connect your providers", id="connect-title", markup=False)
        with Container(id="connect-navigation"):
            labels = self._labels()
            hint = Text("←/→ switch")
            self._navigation_width = labels.cell_len + 4 + hint.cell_len
            yield _ProviderTabs(labels, id="connect-tabs", markup=False)
            yield Static(hint, id="connect-switch-hint", markup=False)
        for index, (_, pane) in enumerate(self._tabs):
            pane.display = index == self._active
            yield pane

    def on_mount(self) -> None:
        if self._active:
            # The LLM pane starts itself when visible; a later tab opened
            # first (``/decision-model``) starts the way a tab switch would.
            self.call_after_refresh(self._tabs[self._active][1].activate)

    def on_resize(self) -> None:
        self.set_class(self.size.width < self._navigation_width, "narrow")
        self.set_class(self.size.height < 18, "short")

    def _can_switch(self) -> bool:
        field = self.focused
        return isinstance(field, (_ProviderTabs, PickerList)) or (
            isinstance(field, Input) and field.id == "provider-filter" and not field.value
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "switch_type":
            return self._can_switch()
        return super().check_action(action, parameters)

    def on_descendant_focus(self) -> None:
        self._update_hint()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "provider-filter":
            self._update_hint()

    def _update_hint(self) -> None:
        self.query_one("#connect-switch-hint", Static).update(
            "←/→ switch" if self._can_switch() else "tab focus"
        )

    def action_switch_type(self, delta: int) -> None:
        _, current = self._tabs[self._active]
        if current.saving:
            return
        current.display = False
        self._active = (self._active + delta) % len(self._tabs)
        self.query_one("#connect-tabs", Static).update(self._labels())
        _, pane = self._tabs[self._active]
        pane.display = True
        pane.activate()

    def action_wizard_back(self) -> None:
        self._tabs[self._active][1].go_back_or_cancel()
