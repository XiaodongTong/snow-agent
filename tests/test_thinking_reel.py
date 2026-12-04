"""The one-line thinking reel: horizontal reveal, vertical line steps, expand."""

from __future__ import annotations

from rich.cells import cell_len

from snow_agent.entrypoints.agent_tui.thinking_reel import (
    ThinkingReel,
    clip_cells,
    summary_line,
)


def _settle(reel: ThinkingReel, width: int = 40, limit: int = 50) -> str:
    for _ in range(limit):
        if not reel.animating:
            break
        reel.tick()
    return reel.view_line(width)


def test_short_chunk_reveals_left_to_right() -> None:
    reel = ThinkingReel()
    reel.push("hello")
    assert reel.view_line(40) == ""
    reel.tick()
    assert reel.view_line(40) == "hell"
    assert reel.animating
    reel.tick()
    assert reel.view_line(40) == "hello"
    assert not reel.animating
    assert cell_len(reel.collapsed_text(40)) <= 40
    assert reel.collapsed_text(40).startswith("▸ thinking  hello")


def test_long_line_scrolls_horizontally_to_the_tail() -> None:
    reel = ThinkingReel()
    text = "abcdefghijklmnopqrstuvwxyz"
    reel.push(text)
    seen: list[str] = []
    for _ in range(20):
        reel.tick()
        seen.append(reel.view_line(8))
        if not reel.animating:
            break
    assert seen[0] == "abcd"
    assert seen[-1] == text[-8:]
    assert all(cell_len(row) <= 8 for row in seen)
    assert _settle(reel, 8) == text[-8:]


def test_multiline_burst_scrolls_one_line_at_a_time() -> None:
    reel = ThinkingReel()
    reel.push("one\ntwo\nthree\n")
    frames = []
    for _ in range(6):
        assert reel.animating
        reel.tick()
        frames.append(reel.view_line(40))
        if not reel.animating:
            break
    assert frames == ["one", "two", "three"]
    assert reel.expanded_body(40) == "one\ntwo\nthree"


def test_single_finished_line_does_not_scroll_vertically() -> None:
    reel = ThinkingReel()
    reel.push("only line\n")
    assert not reel.animating
    assert reel.view_line(40) == "only line"


def test_expand_shows_the_buffer_and_collapse_returns_to_one_row() -> None:
    reel = ThinkingReel()
    reel.push("alpha\nbeta\n")
    _settle(reel)
    reel.toggle()
    assert reel.expanded
    assert reel.expanded_body(20) == "alpha\nbeta"
    assert reel.header_text() == "▾ thinking"
    assert not reel.animating
    reel.toggle()
    assert not reel.expanded
    assert reel.view_line(40) == "beta"
    assert "\n" not in reel.collapsed_text(40)


def test_summary_line_is_the_last_line_clipped_to_width() -> None:
    assert summary_line("step one\nstep two\n", 40) == "step two"
    assert summary_line("   \n", 40) == ""
    clipped = summary_line("思" * 30, 10)
    assert cell_len(clipped) <= 10
    assert clipped.endswith("…")
    assert clip_cells("abcd", 4) == "abcd"
