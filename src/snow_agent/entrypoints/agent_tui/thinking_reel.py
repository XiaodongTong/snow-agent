"""One-line thinking reel.

Collapsed thinking occupies a single row and follows the last non-empty
logical line of the segment. Text that still fits is shown as it arrives,
left to right. Once the line is wider than the row the window stays on its
tail: every update shows the newest cells, and both edges fade toward the
terminal background. When the text moves on to another line the row replaces
the old one with the new, the old line fading out first and the new one
fading in after it, then holds for a while. ctrl+o swaps the row for the
original buffered text until it is pressed again.
"""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

#: Seconds one line replace takes.
REPLACE_SECONDS = 0.3

#: Minimum seconds a line that replaced another stays before the next replace.
DWELL_SECONDS = 0.8

#: The replace follows cubic-bezier(.4, 0, .2, 1): how far the old row is on
#: its way up, and the new row on its way in from below, in the time gone by.
_REPLACE_EASING = (0.4, 0.0, 0.2, 1.0)

#: Cells at each edge of a window wider than the row that fade out.
_EDGE_CELLS = 3

#: Clock reads are compared with this much slack: a replace or a stay that is
#: due is over, never a float rounding short of it.
_EPSILON = 1e-6

#: Text at this opacity or lower is ``dim``. The row paints no background of
#: its own and the terminal default is unknown, so the terminal is the one to
#: blend the text toward it; ``dim`` asks, as Textual's text-opacity does.
_DIM_OPACITY = 0.5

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
    """The leading ``count`` cells of ``text`` (a wide cell is not split)."""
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


def _slice_cells(text: str, start: int, end: int) -> str:
    """Cells ``[start, end)``. A wide cell that would be cut is left out."""
    if end <= 0 or end <= start:
        return ""
    used = 0
    out: list[str] = []
    for char in text:
        wide = cell_len(char)
        next_used = used + wide
        if used >= start and used < end and next_used <= end:
            out.append(char)
        used = next_used
        if used >= end:
            break
    return "".join(out)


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
    """The one-line preview of a finished thinking segment: its last line."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return clip_cells(lines[-1], max(1, width))


_EXPANDED_PREFIX = "  │ "
_EXPANDED_EMPTY = "  │"


def thinking_body_lines(text: str, width: int) -> list[str]:
    """Wrapped thinking text with a light left guide. A long trace keeps the latest rows."""
    width = max(1, width)
    prefix_width = cell_len(_EXPANDED_PREFIX)
    if width > prefix_width:
        prefix, empty, inner_width = _EXPANDED_PREFIX, _EXPANDED_EMPTY, width - prefix_width
    else:
        prefix, empty, inner_width = "", "", width
    rows: list[str] = []
    for source in text.splitlines():
        rows.extend(wrap_cells(source.rstrip(), inner_width))
    while rows and not rows[0].strip():
        rows.pop(0)
    while rows and not rows[-1].strip():
        rows.pop()
    if len(rows) > _MAX_EXPANDED_LINES:
        hidden = len(rows) - _MAX_EXPANDED_LINES
        rows = [f"… {hidden} earlier lines", *rows[-_MAX_EXPANDED_LINES :]]
    if not prefix:
        return rows
    return [prefix + row if row else empty for row in rows]


def style_thinking_collapsed(
    line: str, *, icon_style: Style | None, text_style: Style | None
) -> Text:
    """Style a collapsed ``▸ thinking  …`` line: calm icon + soft italic body."""
    if line.startswith("▸"):
        out = Text()
        out.append("▸", style=icon_style or "")
        out.append(line[1:], style=text_style or "")
        return out
    return Text(line, style=text_style or "")


def style_thinking_window(
    runs: list[tuple[str, float]], *, icon_style: Style | None, text_style: Style | None
) -> Text:
    """Style the collapsed row from its header and its fading text window.

    The header keeps its style; only the window fades at its edges.
    """
    out = Text()
    out.append("▸", style=icon_style or "")
    out.append(f" {_HEADER}  ", style=text_style or "")
    held, held_style = "", ""
    for piece, opacity in runs:
        style = window_style(opacity, text_style) or ""
        if held and style != held_style:
            out.append(held, style=held_style)
            held = ""
        held += piece
        held_style = style
    if held:
        out.append(held, style=held_style)
    return out


def style_thinking_header(
    line: str, *, icon_style: Style | None, text_style: Style | None
) -> Text:
    """Style an expanded ``▾ thinking`` header line."""
    if line.startswith("▾"):
        out = Text()
        out.append("▾", style=icon_style or "")
        out.append(line[1:], style=text_style or "")
        return out
    return Text(line, style=text_style or "")


def style_thinking_body_line(
    line: str, *, icon_style: Style | None, text_style: Style | None
) -> Text:
    """Style one expanded body line: dim guide rail + soft italic thinking text."""
    if line.startswith(_EXPANDED_PREFIX):
        out = Text()
        out.append(_EXPANDED_PREFIX, style=icon_style or "")
        out.append(line[len(_EXPANDED_PREFIX) :], style=text_style or "")
        return out
    if line == _EXPANDED_EMPTY:
        return Text(_EXPANDED_EMPTY, style=icon_style or "")
    return Text(line, style=text_style or "")


def render_thinking_rich_lines(
    lines: list[str],
    *,
    expanded: bool,
    icon_style: Style | None,
    text_style: Style | None,
) -> list[Text]:
    """Turn plain thinking lines (collapsed or expanded) into styled ``Text`` rows."""
    if not lines:
        return []
    if not expanded:
        return [
            style_thinking_collapsed(line, icon_style=icon_style, text_style=text_style)
            for line in lines
        ]
    return [
        style_thinking_header(lines[0], icon_style=icon_style, text_style=text_style),
        *[
            style_thinking_body_line(line, icon_style=icon_style, text_style=text_style)
            for line in lines[1:]
        ],
    ]


_COLLAPSED_PREFIX = "▸ thinking  "
_OPEN_HEADER = "▾ thinking"
_CLOSED_HEADER = "▸ thinking"


def thinking_commit_lines(text: str, width: int, *, expanded: bool) -> list[str]:
    """Lines written into the transcript where the segment happened.

    Collapsed is one labeled row. Expanded is the header plus the body.
    """
    width = max(1, width)
    if not text.strip():
        return []
    if not expanded:
        gap = cell_len(_COLLAPSED_PREFIX)
        if width <= gap:
            return [clip_cells(_CLOSED_HEADER, width)]
        preview = summary_line(text, width - gap)
        if not preview:
            return [clip_cells(_CLOSED_HEADER, width)]
        return [_COLLAPSED_PREFIX + preview]
    body = thinking_body_lines(text, width)
    if not body:
        return [_OPEN_HEADER]
    return [_OPEN_HEADER, *body]


def ease_replace(fraction: float) -> float:
    """How far the replace has gone at ``fraction`` of its time.

    The curve is cubic-bezier(.4, 0, .2, 1) over time: where the old row is on
    its way up, and the new row on its way in from below.
    """
    if fraction <= 0.0:
        return 0.0
    if fraction >= 1.0:
        return 1.0
    x1, y1, x2, y2 = _REPLACE_EASING
    low, high = 0.0, 1.0
    # The curve parameter whose point lies that far along in time.
    while high - low > 1e-7:
        mid = (low + high) / 2
        rest = 1.0 - mid
        if 3.0 * rest * rest * mid * x1 + 3.0 * rest * mid * mid * x2 + mid**3 < fraction:
            low = mid
        else:
            high = mid
    span = (low + high) / 2
    rest = 1.0 - span
    return 3.0 * rest * rest * span * y1 + 3.0 * rest * span * span * y2 + span**3


def tail_window(line: str, width: int) -> tuple[str, bool]:
    """The end of ``line`` that fits ``width`` cells, and whether any of it did not.

    The window keeps to the tail: a line that fits is shown whole from the
    left, a longer one shows its newest cells. A wide character that straddles
    the cut is left out and the space it leaves goes in front.
    """
    text = line.strip()
    total = cell_len(text)
    if total <= width:
        return text, False
    window = _slice_cells(text, total - width, total)
    return " " * (width - cell_len(window)) + window, True


def _edge_runs(window: str, opacity: float) -> list[tuple[str, float]]:
    """Split an overflowing window into runs, each edge fading toward the background."""
    cells = cell_len(window)
    # A window under four cells has no edge to spare: nothing in it fades.
    fade = min(_EDGE_CELLS, cells // 4)
    runs: list[tuple[str, float]] = []
    offset = 0
    for char in window:
        wide = max(1, cell_len(char))
        edge = min(offset, cells - wide - offset)
        value = opacity * min(1.0, (edge + 1) / (fade + 1))
        if runs and runs[-1][1] == value:
            runs[-1] = (runs[-1][0] + char, value)
        else:
            runs.append((char, value))
        offset += wide
    return runs


def window_style(opacity: float, text_style: Style | None) -> Style | None:
    """The style of window text at ``opacity``: ``dim`` once faded to the threshold."""
    if opacity > _DIM_OPACITY:
        return text_style
    return (text_style or Style()) + Style(dim=True)


class ThinkingReel:
    """Buffer plus the collapsed one-row window on the last non-empty line.

    ``push`` records text and tells one logical line from the next by its
    number, so a line equal to the one before is still another line.
    ``view_runs`` is the row: the tail of the line on show, as
    ``(text, opacity)`` runs. ``tick`` moves a replace along ``clock``.
    ``expanded`` replaces the window with the original buffered text until it
    is folded back.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.text = ""
        self.expanded = False
        # The open logical line, and the last non-empty one so far. A line's
        # number is its identity.
        self._number = 0
        self._open_line = ""
        self._latest: tuple[int, str] | None = None
        # The line on the row; the newest line waiting for a replace it may
        # start; the replace in flight (when it began, the line it replaces).
        self._shown: tuple[int, str] | None = None
        self._pending: tuple[int, str] | None = None
        self._replace: tuple[float, str] | None = None
        self._landed: float | None = None  # when the last replace ended

    def reset(self) -> None:
        self.__init__(self.clock)

    def push(self, delta: str) -> None:
        """Append one thinking chunk. Only the last non-empty line reaches the row."""
        if not delta:
            return
        self.text += delta
        before = self._latest
        start = 0
        while True:
            end = delta.find("\n", start)
            if end < 0:
                self._open_line += delta[start:]
                break
            self._open_line += delta[start:end]
            if self._open_line.strip():
                self._latest = (self._number, self._open_line)
            self._number += 1
            self._open_line = ""
            start = end + 1
        if self._open_line.strip():
            self._latest = (self._number, self._open_line)
        latest = self._latest
        if latest is None:
            return  # nothing but blank lines so far
        if before is not None and before[0] == latest[0]:
            # The latest line grew: the row follows its tail, nothing is replaced.
            if self._shown is not None and self._shown[0] == latest[0]:
                self._shown = latest
            elif self._pending is not None and self._pending[0] == latest[0]:
                self._pending = latest
            return
        self._another_line(latest)

    def settle(self) -> None:
        """Put the newest line on the row now. A replace in flight or held back ends."""
        self._shown = self._pending or self._shown
        self._replace = self._pending = None

    def tick(self) -> bool:
        """Move a replace along the clock. True when the row may have changed."""
        now = self.clock()
        replace = self._replace
        if replace is not None:
            if now - replace[0] < REPLACE_SECONDS - _EPSILON:
                return True
            self._replace, self._landed = None, replace[0] + REPLACE_SECONDS
            return True
        shown, pending = self._shown, self._pending
        if pending is not None and shown is not None and self._dwelt(now):
            self._replace = (now, shown[1])
            self._shown, self._pending = pending, None
            return True
        return False

    def is_animating(self) -> bool:
        """Whether a replace is in flight."""
        return not self.expanded and self._replace is not None

    def busy(self) -> bool:
        """Whether the row still needs the clock.

        A replace is to finish, or a newer line is waiting for the last one
        to have stayed long enough.
        """
        return not self.expanded and (self._replace is not None or self._pending is not None)

    def body_width(self, row_width: int) -> int:
        """Cells left for the thinking text after the collapsed header.

        A live row stops one column short of the terminal: the last column
        would wrap. The window is sized to what the row really shows.
        """
        return max(0, row_width - 1 - cell_len(f"▸ {_HEADER}  "))

    def view_runs(self, width: int) -> list[tuple[str, float]]:
        """The text window: ``(text, opacity)`` runs filling ``width`` cells at most."""
        shown = self._shown
        if shown is None:
            return []
        line, opacity = shown[1], 1.0
        replace = self._replace
        if replace is not None:
            gone = ease_replace((self.clock() - replace[0]) / REPLACE_SECONDS)
            if gone < 0.5:
                # The old row is on its way up for the first half of the time.
                line, opacity = replace[1], 1.0 - 2.0 * gone
            else:
                # The new row comes in from below for the second.
                opacity = 2.0 * gone - 1.0
        window, overflowing = tail_window(line, width)
        if not window:
            return []
        if not overflowing:
            return [(window, opacity)]
        return _edge_runs(window, opacity)

    def view_line(self, width: int) -> str:
        """The thinking text currently occupying the single collapsed row."""
        return "".join(piece for piece, _ in self.view_runs(width))

    def collapsed_text(self, width: int) -> str:
        """Header and the text window: one row that stops before the last column."""
        body = self.body_width(width)
        if body <= 0:
            return clip_cells(f"▸ {_HEADER}", max(1, width - 1))
        window = self.view_line(body)
        if not window:
            return f"▸ {_HEADER}"
        return f"▸ {_HEADER}  {window}"

    def header_text(self) -> str:
        """The expanded header. Collapse is this row, not the body under it."""
        return f"▾ {_HEADER}"

    def expanded_body(self, width: int) -> str:
        """Wrapped buffered text. A long trace keeps the latest rows."""
        return "\n".join(thinking_body_lines(self.text, width))

    def _another_line(self, line: tuple[int, str]) -> None:
        """The text moved on to another non-empty line."""
        now = self.clock()
        if self.expanded or self._shown is None:
            # The first line, or an open body: on the row as it is.
            self._shown, self._pending, self._replace = line, None, None
        elif self._replace is not None or not self._dwelt(now):
            # A replace is playing or the last one ended just now: only the
            # newest line is kept, for when the row is free again.
            self._pending = line
        else:
            self._replace = (now, self._shown[1])
            self._shown, self._pending = line, None

    def _dwelt(self, now: float) -> bool:
        """Whether the last replace ended long enough ago for the next to start."""
        return self._landed is None or now - self._landed >= DWELL_SECONDS - _EPSILON
