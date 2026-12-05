"""The current turn, in order, above the input: clickable thinking, then the rest.

Answer and tool lines print into the terminal scrollback on the next user
turn. Until then they stay here, under the thinking row they follow, so a
click hits the header that belongs to that segment.
"""

from __future__ import annotations

import re
from typing import Any

from textual.containers import VerticalGroup
from textual.widgets import Static

from .thinking_row import ThinkingRow

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


class _Held(Static):
    """One already-rendered transcript chunk, plain on screen, raw on flush."""

    DEFAULT_CSS = """
    _Held {
        height: auto;
    }
    """

    def __init__(self, plain: str, raw: str) -> None:
        super().__init__(plain, markup=False)
        self.raw_chunk = raw


class TurnTail(VerticalGroup):
    """Ordered blocks for the turn that is still on the page."""

    DEFAULT_CSS = """
    TurnTail {
        height: auto;
    }
    """

    def __init__(self, printer: Any) -> None:
        super().__init__(id="turn-tail")
        self._printer = printer
        self._writer: Any = None
        self._open: ThinkingRow | None = None

    def attach(self, writer: Any) -> None:
        self._writer = writer

    def emit(self, chunk: str) -> None:
        """Transcript sink: hold the chunk on the page, or pass it through."""
        if self._holding():
            self._mount_chunk(chunk)
            self._trim()
            return
        self._printer(chunk)

    def handle_thinking(self, kind: str, text: str) -> bool:
        """Route one thinking notice to the segment it belongs to."""
        if kind == "clear":
            self._flush_held()
            self._open = None
            return False
        if kind == "drop":
            self._discard_open()
            return False
        if kind == "close":
            row, self._open = self._open, None
            if row is None:
                return False
            return row.handle("close", text)
        if kind != "delta":
            return False
        return self._ensure_open().handle("delta", text)

    def _holding(self) -> bool:
        writer = self._writer
        return writer is not None and bool(writer.visual_thinking)

    def _ensure_open(self) -> ThinkingRow:
        # Keep the same row across deltas. ``is_mounted`` stays false until
        # the mount message is processed, so a second delta in the same turn
        # must not open another row.
        if self._open is not None:
            return self._open
        self._open = ThinkingRow()
        self.mount(self._open)
        return self._open

    def _discard_open(self) -> None:
        row, self._open = self._open, None
        if row is not None and row.is_mounted:
            row.remove()

    def _mount_chunk(self, chunk: str) -> None:
        plain = _SGR_RE.sub("", chunk).strip("\n")
        if plain.strip() == "":
            return
        self.mount(_Held(plain, chunk if chunk.endswith("\n") else chunk + "\n"))

    def _flush_held(self) -> None:
        """Print the turn into the scrollback and drop the widgets."""
        if not self._holding():
            self._open = None
            for child in list(self.children):
                child.remove()
            return
        parts: list[str] = []
        width = self.size.width or 80
        for child in list(self.children):
            if isinstance(child, ThinkingRow):
                text = child.plain_commit(width)
            else:
                text = getattr(child, "raw_chunk", "")
            if text:
                parts.append(text if text.endswith("\n") else text + "\n")
            if child is self._open:
                self._open = None
            child.remove()
        blob = "".join(parts)
        if blob:
            self._printer(blob)

    def _trim(self) -> None:
        """Move the oldest blocks into the scrollback once the page is full."""
        try:
            budget = max(6, int(self.app.size.height) - 6)
        except Exception:  # noqa: BLE001 - before the first layout pass
            return
        while len(self.children) > 1 and self._lines() > budget:
            child = self.children[0]
            if isinstance(child, ThinkingRow):
                text = child.plain_commit(self.size.width or 80)
            else:
                text = getattr(child, "raw_chunk", "")
            if text:
                self._printer(text if text.endswith("\n") else text + "\n")
            if child is self._open:
                self._open = None
            child.remove()

    def _lines(self) -> int:
        total = 0
        for child in self.children:
            content = str(getattr(child, "renderable", ""))
            total += content.count("\n") + 1
        return total
