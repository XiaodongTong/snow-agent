"""The one-line thinking reel: last line, tail window, line replace, then expand."""

from __future__ import annotations

import pytest
from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette
from snow_agent.entrypoints.agent_tui.thinking_reel import (
    DWELL_SECONDS,
    REPLACE_SECONDS,
    ThinkingReel,
    clip_cells,
    ease_replace,
    render_thinking_rich_lines,
    summary_line,
    thinking_commit_lines,
)
from snow_agent.entrypoints.agent_tui.thinking_row import ThinkingRow

#: Cells the collapsed header takes before the text window: ``▸ thinking  ``.
_HEADER_CELLS = 12

#: A replace is over a moment after its time, never a float rounding short of it.
_OVER = 0.001


class _Clock:
    """Time that only moves when a test moves it."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _frame(reel: ThinkingReel, width: int = 40) -> tuple[str, bool]:
    """The line on the row and whether it is shown bright or faded."""
    (piece, opacity), = reel.view_runs(width)
    return piece, opacity > 0.5


def _land(reel: ThinkingReel, clock: _Clock) -> None:
    """Let the replace in flight run its whole course."""
    clock.advance(REPLACE_SECONDS + _OVER)
    assert reel.tick()


def _dim_cells(text: Text) -> list[bool]:
    """Per cell of a styled row, whether the live page would draw it dim."""
    dim = [False] * len(text.plain)
    for span in text.spans:
        if isinstance(span.style, str):
            continue
        if span.style is not None and span.style.dim:
            for index in range(span.start, span.end):
                dim[index] = True
    return dim


def _faded_cells(row: ThinkingRow, width: int) -> list[bool]:
    line = row.rich_lines(width)[0]
    assert line.plain == row.lines(width)[0]
    return _dim_cells(line)


def test_short_text_prints_left_to_right_as_it_arrives() -> None:
    reel = ThinkingReel(_Clock())
    acc = ""
    for char in "hello":
        reel.push(char)
        acc += char
        assert reel.view_line(40) == acc
        assert not reel.is_animating() and not reel.busy()
    assert reel.collapsed_text(40) == "▸ thinking  hello"


def test_only_the_last_non_empty_line_is_on_the_row() -> None:
    """Breaks in their own chunks, a chunk of many lines, blank and space-only tails."""
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("one")
    assert reel.view_line(40) == "one" and not reel.is_animating()
    reel.push("\n")  # the break arrives on its own
    assert reel.view_line(40) == "one"
    reel.push("  \t ")  # whitespace after it is no line yet
    assert reel.view_line(40) == "one" and not reel.is_animating()
    reel.push("two")  # the line's content arrives in a later chunk
    assert reel.is_animating()
    _land(reel, clock)
    assert reel.view_line(40) == "two"
    reel.push(" three ")
    # leading and trailing whitespace dropped, the whitespace inside kept
    assert reel.view_line(40) == "two three" and not reel.busy()

    clock = _Clock()
    burst = ThinkingReel(clock)
    burst.push("a\nb\n\nc   \n\n\t\n")
    # one chunk with several lines: the last non-empty one is the row at once
    assert burst.view_line(40) == "c" and not burst.is_animating()
    assert burst.text == "a\nb\n\nc   \n\n\t\n"  # the buffer keeps every line
    # another such chunk once a line is on the row: one replace, straight to the newest
    burst.push("\nd\ne\n")
    assert burst.is_animating() and _frame(burst) == ("c", True)
    _land(burst, clock)
    assert burst.view_line(40) == "e" and not burst.busy()


def test_equal_lines_are_still_another_line() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("same")
    reel.push("\nsame")
    assert reel.is_animating()  # by its number, not by its text
    assert _frame(reel) == ("same", True)  # the old line, as it was
    clock.advance(0.12)
    assert _frame(reel) == ("same", False)  # the new one, fading in
    _land(reel, clock)
    assert _frame(reel) == ("same", True) and not reel.is_animating()


def test_a_line_that_grows_only_follows_its_tail() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("0123456789a")
    assert reel.view_line(8) == "3456789a"  # the newest cells at once
    assert not reel.busy()
    reel.push("bc")
    assert reel.view_line(8) == "56789abc" and not reel.busy()
    # no new text, no movement, and the clock is left alone
    clock.advance(5.0)
    assert reel.view_line(8) == "56789abc" and not reel.tick() and not reel.busy()
    # the terminal got wider: the same line lines up on the columns it has now
    assert reel.view_line(11) == "23456789abc"
    assert reel.view_line(12) == "123456789abc"
    assert reel.view_line(30) == "0123456789abc" and not reel.busy()


def test_wide_characters_are_never_cut_in_half() -> None:
    reel = ThinkingReel()
    reel.push("中文字符abc")
    assert reel.view_line(20) == "中文字符abc"
    for width in range(1, 12):
        window = reel.view_line(width)
        assert cell_len(window) <= width
        assert window.endswith("c")  # always the tail, flush with the right edge
        assert "中文字符abc".endswith(window.lstrip(" "))  # whole characters only
    # a wide character straddling the cut is left out, its space goes in front
    assert reel.view_line(6) == " 符abc"
    assert reel.view_line(4) == " abc"


def test_only_an_overflowing_window_fades_at_both_edges() -> None:
    reel = ThinkingReel()
    reel.push("0123456789abcde")
    assert reel.view_runs(15) == [("0123456789abcde", 1.0)]  # exactly the width
    assert reel.view_runs(20) == [("0123456789abcde", 1.0)]  # room to spare
    runs = reel.view_runs(10)
    assert "".join(piece for piece, _ in runs) == "56789abcde"
    assert [round(opacity, 3) for _, opacity in runs] == [0.333, 0.667, 1.0, 0.667, 0.333]
    assert runs[0][1] < runs[1][1] and runs[-1][1] < runs[-2][1]
    # a window too small to have an edge of its own stays readable: nothing fades
    assert reel.view_runs(3) == [("cde", 1.0)]
    assert reel.view_runs(7) == [("8", 0.5), ("9abcd", 1.0), ("e", 0.5)]


def test_row_fades_the_window_with_dim_and_keeps_the_header_plain() -> None:
    """The row stops before the last column; only an overflowing window is dim at its edges."""
    row = ThinkingRow(palette=default_transcript_palette())
    row.reel.push("x" * 27)  # all that fits at 40 columns
    assert cell_len(row.lines(40)[0]) == 39
    assert _faded_cells(row, 40) == [False] * 39
    row.reel.push("xxx")  # three cells too many
    edges = [False] * _HEADER_CELLS + [True, True] + [False] * 23 + [True, True]
    assert _faded_cells(row, 40) == edges
    # a faded cell keeps the thinking style, soft italic, only dim
    window = row.rich_lines(40)[0].spans[-1]
    assert (window.start, window.end) == (37, 39)
    assert window.style.dim and window.style.italic
    header = row.rich_lines(40)[0].spans[0]
    assert (header.start, header.end) == (0, 1) and not header.style.dim
    # no palette: the fade is all the styling there is
    bare = ThinkingRow()
    bare.reel.push("x" * 40)
    assert _faded_cells(bare, 40) == edges
    # no room for text: the header alone, clipped to the row
    narrow = ThinkingRow()
    assert narrow.lines(40) == []  # no text, no row
    narrow.reel.push("text")
    assert narrow.lines(13) == ["▸ thinking"]
    assert cell_len(narrow.lines(8)[0]) == 7


def test_replace_eases_along_cubic_bezier_4_0_2_1() -> None:
    assert ease_replace(0.0) == 0.0 and ease_replace(1.0) == 1.0
    assert ease_replace(-1.0) == 0.0 and ease_replace(2.0) == 1.0
    # on cubic-bezier(.4, 0, .2, 1) the curve parameter .5 lies at time .35 and
    # halfway up, and the row is .7756 of the way up at half the time
    assert ease_replace(0.35) == pytest.approx(0.5, abs=1e-6)
    assert ease_replace(0.5) == pytest.approx(0.7756, abs=1e-4)
    last = 0.0
    for step in range(1, 101):
        value = ease_replace(step / 100)
        assert value >= last
        last = value


def test_replace_fades_the_old_line_out_then_the_new_one_in() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    start = clock.now
    reel.push("old line")
    reel.push("\nnew line")
    assert reel.is_animating() and reel.busy()
    assert reel.tick() and _frame(reel) == ("old line", True)  # as it was
    clock.now = start + 0.06
    assert _frame(reel) == ("old line", True)
    clock.now = start + 0.09
    assert _frame(reel) == ("old line", False)  # on its way out
    clock.now = start + 0.12
    assert _frame(reel) == ("new line", False)  # the new one, coming in
    clock.now = start + 0.2
    assert _frame(reel) == ("new line", True)
    clock.now = start + REPLACE_SECONDS
    assert reel.tick() and _frame(reel) == ("new line", True)
    assert not reel.is_animating() and not reel.busy() and not reel.tick()


def test_lines_during_a_replace_and_the_hold_keep_only_the_newest() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    start = clock.now
    reel.push("one")
    reel.push("\ntwo")  # a replace starts at once
    clock.now = start + 0.1
    reel.push("\nthree")  # mid-replace: kept for later, not played
    assert _frame(reel) == ("one", False)
    clock.now = start + 0.2
    reel.push("\nfour")  # newer still: three is dropped
    clock.now = start + REPLACE_SECONDS
    assert reel.tick()
    assert _frame(reel) == ("two", True) and not reel.is_animating() and reel.busy()
    held = start + REPLACE_SECONDS + DWELL_SECONDS
    clock.now = held - 0.01
    assert not reel.tick() and _frame(reel) == ("two", True)  # two stays its 800ms
    reel.push(" more")  # the waiting line grows meanwhile
    clock.now = held + _OVER
    assert reel.tick() and reel.is_animating()  # one replace, straight to the newest
    clock.now = held + 0.12
    assert _frame(reel) == ("four more", False)
    _land(reel, clock)
    assert _frame(reel) == ("four more", True)
    assert not reel.busy() and not reel.tick()
    assert reel.text == "one\ntwo\nthree\nfour more"


def test_the_line_dropped_in_a_burst_never_reaches_the_row() -> None:
    """Every frame of a burst shows the first line, the second, then the last."""
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("one")
    reel.push("\ntwo")
    seen = set()
    for _ in range(400):  # four seconds, 10ms at a time
        clock.advance(0.01)
        if clock.now >= 100.2 and "four" not in reel.text:
            reel.push("\nthree" if "three" not in reel.text else "\nfour")
        reel.tick()
        seen.add(reel.view_line(40))
    assert seen == {"one", "two", "four"}


def test_a_landed_line_stays_before_the_next_replace() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("one")
    reel.push("\ntwo")
    _land(reel, clock)
    clock.advance(0.1)  # two landed 100ms ago
    reel.push("\nthree")
    assert _frame(reel) == ("two", True) and not reel.is_animating() and reel.busy()
    clock.advance(DWELL_SECONDS - 0.12)
    assert not reel.tick() and _frame(reel) == ("two", True)
    clock.advance(0.02)
    assert reel.tick() and reel.is_animating()
    # a line that lands and keeps growing follows its tail; nothing restarts
    landed = ThinkingReel(_Clock())
    landed.push("one")
    landed.push("\ntwo is longer now")
    _land(landed, landed.clock)
    assert not landed.busy()
    landed.push(" and longer")
    assert landed.view_line(40) == "two is longer now and longer" and not landed.busy()


def test_settle_puts_the_newest_line_on_the_row_and_ends_the_replace() -> None:
    clock = _Clock()
    reel = ThinkingReel(clock)
    reel.push("one")
    reel.push("\ntwo")
    clock.advance(0.1)
    reel.push("\nthree")
    reel.settle()
    assert reel.view_line(40) == "three" and not reel.busy() and not reel.tick()
    idle = ThinkingReel(_Clock())
    idle.push("one")
    idle.settle()
    assert idle.view_line(40) == "one" and not idle.busy()


def test_expand_shows_the_buffer_and_collapse_returns_to_one_row() -> None:
    reel = ThinkingReel(_Clock())
    reel.push("alpha\nbeta\n")
    reel.expanded = True
    assert reel.expanded
    assert reel.expanded_body(20) == "  │ alpha\n  │ beta"
    assert reel.header_text() == "▾ thinking"
    assert not reel.is_animating() and not reel.busy()
    reel.push("gamma\n")  # lines keep arriving while the body is open
    assert not reel.busy()
    reel.expanded = False
    reel.settle()
    assert not reel.expanded
    assert reel.view_line(40) == "gamma"
    assert "\n" not in reel.collapsed_text(40)


def test_commit_line_is_labeled_and_expanded_keeps_every_line() -> None:
    assert thinking_commit_lines("step one\nstep two\n", 40, expanded=False) == [
        "▸ thinking  step two"
    ]
    opened = thinking_commit_lines("alpha\nbeta\n", 40, expanded=True)
    assert opened[0] == "▾ thinking"
    assert opened[1:] == ["  │ alpha", "  │ beta"]


def test_thinking_rich_lines_style_icons_guide_and_italic_body() -> None:
    icon = Style(color="#5E6878")
    body = Style(color="#8892A2", italic=True)
    collapsed = render_thinking_rich_lines(
        ["▸ thinking  step two"], expanded=False, icon_style=icon, text_style=body
    )
    assert len(collapsed) == 1
    assert collapsed[0].plain == "▸ thinking  step two"
    assert collapsed[0].spans[0].style == icon
    assert collapsed[0].spans[1].style == body

    lines = thinking_commit_lines("first\n\nsecond\n", 40, expanded=True)
    assert lines == ["▾ thinking", "  │ first", "  │", "  │ second"]
    expanded = render_thinking_rich_lines(
        lines, expanded=True, icon_style=icon, text_style=body
    )
    assert [row.plain for row in expanded] == lines
    # Body rows carry non-italic guide prefix + italic body text
    assert expanded[1].spans[0].style == icon
    assert expanded[1].spans[1].style == body
    assert expanded[2].plain == "  │"
    assert expanded[2].style == icon


def test_summary_line_is_the_last_line_clipped_to_width() -> None:
    assert summary_line("step one\nstep two\n", 40) == "step two"
    assert summary_line("   \n", 40) == ""
    clipped = summary_line("思" * 30, 10)
    assert cell_len(clipped) <= 10
    assert clipped.endswith("…")
    assert clip_cells("abcd", 4) == "abcd"


def test_opened_trace_folds_the_same_rows_into_the_scrollback() -> None:
    """An opened trace folds at the page width; the scrollback keeps those rows.

    The page reserves the last cell, so a line of the trace breaks where the
    page broke it, also after the row has left the page.
    """
    row = ThinkingRow()
    row.reel.push("思考追踪内容与中文宽字符混合" * 20 + "\n" + "定位并核对调用链路" * 20)
    row.set_expanded(True, 100)
    page = row.lines(100)
    assert len(page) > 4
    assert max(map(cell_len, page)) <= 99
    assert row.commit(100).splitlines() == page
