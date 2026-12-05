"""Live-region thinking row: one scrolling line, click the header to open it.

The inline chat does not track the mouse, so the same toggle is ``ctrl+e``.
A click on the header still toggles when a click event is delivered. While
the row is collapsed the whole line is that header; once open, only the top
line folds it again. Printed scrollback is not rewritten.
"""

from __future__ import annotations

from typing import Any

from textual.widgets import Static

from .thinking_reel import ThinkingReel

_TICK_SECONDS = 0.04


class ThinkingRow(Static):
    """Collapsed by default. Hidden until the current turn has thinking text."""

    DEFAULT_CSS = """
    ThinkingRow {
        height: auto;
        color: $text-muted;
        display: none;
    }
    """

    def __init__(self) -> None:
        super().__init__("", id="thinking-row", markup=False)
        self._reel = ThinkingReel()
        self._timer: Any = None

    @property
    def expanded(self) -> bool:
        return self._reel.expanded

    @property
    def animating(self) -> bool:
        return self._reel.is_animating(self._body_width())

    def handle(self, kind: str, text: str) -> None:
        """Transcript listener: ``delta`` appends text, ``clear`` drops the row."""
        if kind == "clear":
            self._reel.reset()
            self._stop_timer()
            self.update("")
            self.display = False
            return
        if kind != "delta":
            return
        self._reel.push(text)
        if not self._reel.expanded:
            self._reel.tick(self._body_width())
        self.display = True
        self._sync()
        self._ensure_timer()

    def toggle(self) -> None:
        """Expand the buffered text, or collapse back to the one scrolling row."""
        self._reel.toggle()
        if not self._reel.text.strip():
            return
        self.display = True
        if not self._reel.expanded:
            self._reel.tick(self._body_width())
        self._sync()
        if self.animating:
            self._ensure_timer()
        elif self._reel.expanded:
            self._stop_timer()

    def on_click(self, event: Any) -> None:
        """The header toggles. On an open block that is the first line only."""
        if not self._reel.expanded or getattr(event, "y", 0) == 0:
            self.toggle()
        event.stop()

    def on_resize(self, event: Any) -> None:
        if self.display:
            self._sync()

    def on_unmount(self) -> None:
        self._stop_timer()

    def _sync(self) -> None:
        width = self._width()
        if self._reel.expanded:
            body = self._reel.expanded_body(width)
            text = self._reel.header_text()
            if body:
                text = text + "\n" + body
            self.update(text)
            return
        self.update(self._reel.collapsed_text(width))

    def _tick(self) -> None:
        width = self._body_width()
        if not self._reel.is_animating(width):
            self._stop_timer()
            return
        self._reel.tick(width)
        self._sync()
        if not self._reel.is_animating(width):
            self._stop_timer()

    def _ensure_timer(self) -> None:
        if self._timer is not None or not self.is_mounted or not self.animating:
            return
        self._timer = self.set_interval(_TICK_SECONDS, self._tick)

    def _body_width(self) -> int:
        return self._reel.body_width(self._width())

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _width(self) -> int:
        width = self.size.width
        if width <= 0:
            try:
                width = int(self.app.size.width)
            except Exception:  # noqa: BLE001 - before the first layout pass
                width = 80
        return max(1, width)
