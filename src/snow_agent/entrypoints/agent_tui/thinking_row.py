"""One thinking segment on the page: a single line until its header is clicked.

Click the collapsed row to open the full text. Click the header again to
fold it. The row stays where the segment happened; it is not a bottom dock
and it is not a key binding.
"""

from __future__ import annotations

from typing import Any

from textual.widgets import Static

from .thinking_reel import ThinkingReel, thinking_commit_lines

_TICK_SECONDS = 0.04


class ThinkingRow(Static):
    """Collapsed by default. Stays mounted after the segment closes."""

    DEFAULT_CSS = """
    ThinkingRow {
        height: auto;
        color: $text-muted;
        display: none;
    }
    """

    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._reel = ThinkingReel()
        self._timer: Any = None

    @property
    def expanded(self) -> bool:
        return self._reel.expanded

    @property
    def animating(self) -> bool:
        return self._reel.is_animating(self._body_width())

    def handle(self, kind: str, text: str) -> bool:
        """``delta`` appends. ``close`` settles the row and reports if it is open."""
        if kind == "drop":
            self._reel.reset()
            self._stop_timer()
            self.update("")
            self.display = False
            return False
        if kind != "delta" and kind != "close":
            return False
        if kind == "delta":
            self._reel.push(text)
            if not self._reel.expanded:
                self._reel.tick(self._body_width())
            self.display = True
            self._sync()
            self._ensure_timer()
            return False
        expanded = self._reel.expanded and bool(self._reel.text.strip())
        self._stop_timer()
        self._reel.settle(self._body_width())
        self.display = bool(self._reel.text.strip())
        self._sync()
        return expanded

    def plain_commit(self, width: int) -> str:
        """The scrollback text for this segment, collapsed or opened as shown."""
        lines = thinking_commit_lines(
            self._reel.text, max(1, width), expanded=self._reel.expanded
        )
        if not lines:
            return ""
        return "\n".join(lines) + "\n"

    def toggle(self) -> None:
        """Open the full text, or fold it back to the one line."""
        if not self._reel.text.strip():
            return
        self._reel.toggle()
        self.display = True
        if not self._reel.expanded:
            self._reel.settle(self._body_width())
        self._sync()
        if self.animating:
            self._ensure_timer()
        else:
            self._stop_timer()

    def on_click(self, event: Any) -> None:
        """Collapsed: the whole row opens. Open: only the header line folds it."""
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
