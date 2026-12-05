"""One-line thinking reel.

Collapsed thinking occupies a single row. Text that still fits is shown as it
arrives, left to right. Once it is wider than the row, the same text shifts
left like a marquee so the newest cells stay in view. ctrl+o swaps the
marquee for the original buffered text until it is pressed again.
"""

from __future__ import annotations

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

#: Cells the marquee advances per tick once the line is wider than the row.
_STEP = 2

#: When a burst is this far ahead of the marquee, skip to the tail and only
#: slide the last stretch. A multi-kilobyte paste must not spin for a minute.
_MAX_LAG = 48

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


class ThinkingReel:
    """Buffer plus the collapsed one-row marquee.

    ``push`` records text. While the flattened line fits in the row it is
    shown in full. ``tick`` slides the window left only after the line is
    wider than that row. ``expanded`` replaces the marquee with the original
    buffered text until it is folded back.
    """

    def __init__(self) -> None:
        self.text = ""
        self.expanded = False
        self._flat = ""
        self._end = 0  # right edge of the marquee, in cells of the shown line

    def reset(self) -> None:
        self.__init__()

    def push(self, delta: str) -> None:
        """Append one thinking chunk. Newlines stay in the buffer, not the row."""
        if not delta:
            return
        self.text += delta
        self._append_flat(delta)

    def settle(self, width: int) -> None:
        """Stop the marquee on the newest cells. An open body stays open."""
        del width
        if self.expanded:
            return
        self._end = cell_len(self._shown_text())

    def tick(self, width: int) -> None:
        """Advance the marquee one step. A line that still fits just catches up."""
        if self.expanded:
            return
        target = cell_len(self._shown_text())
        width = max(1, width)
        if target <= width:
            self._end = target
            return
        if self._end < width:
            # The row just filled. Park on the left side for this frame, unless
            # the burst is already too long to slide from the start.
            if target - width > _MAX_LAG:
                self._end = target - _MAX_LAG
            else:
                self._end = width
                return
        elif target - self._end > _MAX_LAG:
            self._end = target - _MAX_LAG
        if self._end < target:
            self._end = min(target, self._end + _STEP)

    def is_animating(self, width: int) -> bool:
        """Whether another tick would slide the row. A fitting line does not."""
        if self.expanded:
            return False
        target = cell_len(self._shown_text())
        width = max(1, width)
        return target > width and self._end < target

    def body_width(self, row_width: int) -> int:
        """Cells left for the thinking text after the collapsed header."""
        gap = cell_len(f"▸ {_HEADER}  ")
        return max(1, row_width - gap)

    def view_line(self, width: int) -> str:
        """The thinking text currently occupying the single collapsed row."""
        width = max(1, width)
        shown = self._shown_text()
        target = cell_len(shown)
        if target <= width:
            return shown
        end = self._end if self._end >= width else width
        end = min(end, target)
        start = max(0, end - width)
        return _slice_cells(shown, start, end)

    def collapsed_text(self, width: int) -> str:
        """Header and the one-line text, clipped to one row of ``width``."""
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
        return "\n".join(thinking_body_lines(self.text, width))

    def _shown_text(self) -> str:
        """The one-line marquee source. A trailing break is not a blank cell."""
        return self._flat.rstrip(" ")

    def _append_flat(self, delta: str) -> None:
        """Fold breaks into single spaces so the row stays one line."""
        for char in delta:
            if char.isspace():
                if self._flat and not self._flat.endswith(" "):
                    self._flat += " "
                continue
            self._flat += char
