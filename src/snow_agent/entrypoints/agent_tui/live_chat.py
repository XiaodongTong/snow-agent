"""Exit choices for a running chat."""

from collections.abc import Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Static

from .inline_card import InlineCardScreen


class BackgroundExitScreen(InlineCardScreen):
    """Confirm leaving a running session in the background or stopping it."""

    BINDINGS = [
        Binding("y,Y,enter", "background", "Run in background & exit", priority=True),
        Binding("escape,n,N", "cancel", "Cancel", priority=True),
    ]

    def __init__(self, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(cancel_exit_window)

    def compose(self) -> ComposeResult:
        with Vertical(id="background-exit", classes="inline-card"):
            yield Static("Task still running", classes="card-title", markup=False)
            yield Static(
                "This session can keep running in the background. "
                "Return anytime with /resume.",
                id="background-exit-notice",
                classes="card-hint",
                markup=False,
            )
            yield Static(
                "y run in background & exit · ctrl+c stop & exit · esc cancel",
                classes="card-hint",
                markup=False,
            )

    def action_background(self) -> None:
        self.dismiss("background")

    def action_stop_and_exit(self) -> None:
        self.dismiss("stop")

    def action_cancel(self) -> None:
        self.dismiss("cancel")
