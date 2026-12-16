"""Animated busy line for the guided setup's status widgets.

While the wizard waits on the catalog, model discovery or the save worker,
its status line shows the chat status bar's spinner frame, the message and
the elapsed seconds, refreshed on a timer. An idle wizard writes nothing:
the timer starts when a busy message is set and stops when the wait ends,
on every stage change and on unmount.
"""

from __future__ import annotations

import time
from typing import Any

from .status import SPINNER_FRAMES, STATUS_TICK_SECONDS


class BusyStatus:
    """Animate one status Static while a single wait is in flight."""

    def __init__(self) -> None:
        self._timer: Any = None
        self._widget: Any = None
        self._message = ""
        self._started: float | None = None

    def start(self, widget: Any, message: str) -> None:
        """Show ``message`` with a spinner and elapsed seconds on ``widget``."""
        self.stop()
        if widget is None:
            return
        self._widget = widget
        self._message = message
        self._started = time.monotonic()
        widget.display = True
        self._render()
        self._timer = widget.set_interval(STATUS_TICK_SECONDS, self._render)

    def stop(self) -> None:
        """End the animation; the widget keeps whatever text is on it."""
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self._widget = None
        self._started = None

    def _render(self) -> None:
        if self._widget is None or self._started is None:
            return
        elapsed = time.monotonic() - self._started
        frame = SPINNER_FRAMES[int(elapsed / STATUS_TICK_SECONDS) % len(SPINNER_FRAMES)]
        self._widget.update(f"{frame} {self._message} · {int(elapsed)}s")
