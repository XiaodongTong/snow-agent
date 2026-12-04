"""One-line thinking reel.

Collapsed thinking occupies a single row. A chunk with no line break scrolls
that row horizontally: characters reveal left to right, and once the row is
wider than the viewport the window slides so the tail stays visible. A chunk
that carries several lines scrolls the same row vertically, one line at a
time. The header toggles an expanded reading of the buffered text.
"""

from __future__ import annotations

from rich.cells import cell_len

#: Cells revealed per horizontal tick. Short chunks finish in a step or two;
#: the row reads as text clattering in rather than a slow marquee.
_H_STEP = 4

#: When a horizontal update is this far ahead of the reveal, snap forward and
#: only animate the tail. A multi-kilobyte line must not spin for a minute.
_MAX_H_LAG = 80

#: Vertical frames kept from one burst. The first line and the newest tail
#: still scroll by; the middle is skipped so a long paste stays one row.
_MAX_VERTICAL_FRAMES = 6

#: Expanded body rows kept in the live region (the latest ones). The buffer
#: still holds the whole segment; anything older is counted on the marker.
_MAX_EXPANDED_LINES = 80

_HEADER = "thinking"
_ELLIPSIS = "…"


def clip_cells(text: str, width: int) -> str:
    """Cut ``text`` to ``width`` cells, marking an overflow with an ellipsis."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return _ELLIPSIS
    limit = width - cell_len(_ELLIPSIS)
    used = 0
    out: list[str] = []
    for char in text:
        wide = cell_len(char)
        if used + wide > limit:
            break
        out.append(char)
        used += wide
    return "".join(out) + _ELLIPSIS


def _prefix_cells(text: str, count: int) -> str:
    """The leading ``count`` cells of ``text`` (the last cell is not split)."""
    if count <= 0:
        return ""
    used = 0
    out: list[str] = []
    for char in text:
        wide = cell_len(char)
        if used + wide > count:
            break
        out.append(char)
        used += wide
    return "".join(out)


def _tail_cells(text: str, width: int) -> str:
    """The trailing ``width`` cells of ``text``."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    used = 0
    out: list[str] = []
    for char in reversed(text):
        wide = cell_len(char)
        if used + wide > width:
            break
        out.append(char)
        used += wide
    out.reverse()
    return "".join(out)


def _window(text: str, shown: int, width: int) -> str:
    """Viewport on the revealed prefix: the tail once it passes ``width``."""
    revealed = _prefix_cells(text, shown)
    if cell_len(revealed) <= width:
        return revealed
    return _tail_cells(revealed, width)


def wrap_cells(text: str, width: int) -> list[str]:
    """Fold ``text`` into rows of at most ``width`` cells. Empty stays one row."""
    width = max(1, width)
    if text == "":
        return [""]
    rows: list[str] = []
    used = 0
    buf: list[str] = []
    for char in text:
        wide = max(1, cell_len(char))
        if used and used + wide > width:
            rows.append("".join(buf))
            buf = []
            used = 0
        buf.append(char)
        used += wide
    rows.append("".join(buf))
    return rows


def summary_line(text: str, width: int) -> str:
    """The one scrollback row for a finished thinking segment: its last line."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return clip_cells(lines[-1], max(1, width))


class ThinkingReel:
    """Buffer plus the collapsed one-row animation.

    ``push`` only records text and picks horizontal or vertical mode. ``tick``
    advances one frame. ``expanded`` replaces the animation with the buffered
    text until toggled off.
    """

    def __init__(self) -> None:
        self.text = ""
        self.expanded = False
        self._line = ""
        self._shown = 0
        self._queue: list[str] = []
        self._visible = ""
        self._mode = "idle"  # idle | h | v

    def reset(self) -> None:
        self.__init__()

    def toggle(self) -> None:
        if not self.text.strip():
            return
        self.expanded = not self.expanded

    def push(self, delta: str) -> None:
        """Absorb one thinking chunk and choose how the single row moves."""
        if not delta:
            return
        self.text += delta
        if "\n" not in delta:
            self._line += delta
            if self._mode != "v":
                self._mode = "h"
            return
        parts = delta.split("\n")
        first = self._line + parts[0]
        completed = [first] if first.strip() else []
        completed.extend(piece for piece in parts[1:-1] if piece.strip())
        self._line = parts[-1]
        self._shown = 0
        if self._mode == "v" or len(completed) >= 2:
            self._enqueue(completed)
            return
        if completed:
            self._visible = completed[0]
        self._mode = "h" if self._line else "idle"

    def tick(self) -> None:
        """Advance one collapsed frame. Expanded reading does not animate."""
        if self.expanded:
            return
        if self._mode == "v":
            if self._queue:
                self._visible = self._queue.pop(0)
            if not self._queue:
                self._mode = "h" if self._line else "idle"
                self._shown = 0
            return
        if self._mode != "h":
            return
        target = cell_len(self._line)
        if target - self._shown > _MAX_H_LAG:
            self._shown = target - _MAX_H_LAG
        if self._shown < target:
            self._shown = min(target, self._shown + _H_STEP)
        if self._shown >= target:
            self._mode = "idle"

    @property
    def animating(self) -> bool:
        """Whether another collapsed tick would change the row."""
        if self.expanded:
            return False
        if self._mode == "v":
            return bool(self._queue) or bool(self._line)
        if self._mode == "h":
            return self._shown < cell_len(self._line)
        return False

    def view_line(self, width: int) -> str:
        """The thinking text currently occupying the single collapsed row."""
        width = max(1, width)
        if self._mode == "h":
            if self._shown > 0:
                return _window(self._line, self._shown, width)
            # Reveal has not started: keep the previous row on screen.
            return clip_cells(self._visible, width)
        if self._mode == "v":
            return clip_cells(self._visible, width)
        if self._line:
            return _window(self._line, cell_len(self._line), width)
        return clip_cells(self._visible, width)

    def collapsed_text(self, width: int) -> str:
        """Header and the scrolling text, clipped to one row of ``width``."""
        prefix = f"▸ {_HEADER}  "
        gap = cell_len(prefix)
        if width <= gap:
            return clip_cells(f"▸ {_HEADER}", width)
        body = self.view_line(width - gap)
        if not body:
            return prefix.rstrip()
        return prefix + body

    def header_text(self) -> str:
        """The expanded header. Collapse is this row, not the body under it."""
        return f"▾ {_HEADER}"

    def expanded_body(self, width: int) -> str:
        """Wrapped buffered text. A long trace keeps the latest rows."""
        width = max(1, width)
        rows: list[str] = []
        for source in self.text.splitlines():
            rows.extend(wrap_cells(source.rstrip(), width))
        while rows and not rows[0].strip():
            rows.pop(0)
        while rows and not rows[-1].strip():
            rows.pop()
        if not rows:
            return ""
        if len(rows) <= _MAX_EXPANDED_LINES:
            return "\n".join(rows)
        hidden = len(rows) - _MAX_EXPANDED_LINES
        tail = rows[-_MAX_EXPANDED_LINES :]
        return "\n".join([f"… {hidden} earlier lines", *tail])

    def _enqueue(self, lines: list[str]) -> None:
        if not lines and not self._queue:
            self._mode = "h" if self._line else "idle"
            return
        self._queue.extend(lines)
        if len(self._queue) > _MAX_VERTICAL_FRAMES:
            # First row, then the newest tail: the middle of a long paste is skipped.
            tail = self._queue[-(_MAX_VERTICAL_FRAMES - 1) :]
            self._queue = [self._queue[0], *tail]
        self._mode = "v"
