"""The one-line thinking reel: type left to right, then marquee, then expand."""

from __future__ import annotations

from rich.cells import cell_len

from snow_agent.entrypoints.agent_tui.thinking_reel import (
    ThinkingReel,
    clip_cells,
    summary_line,
    thinking_commit_lines,
)


def _settle(reel: ThinkingReel, width: int = 40, limit: int = 80) -> str:
    for _ in range(limit):
        if not reel.is_animating(width):
            break
        reel.tick(width)
    return reel.view_line(width)


def test_short_text_prints_left_to_right_as_it_arrives() -> None:
    reel = ThinkingReel()
    acc = ""
    for char in "hello":
        reel.push(char)
        reel.tick(40)
        acc += char
        assert reel.view_line(40) == acc
        assert not reel.is_animating(40)
    assert cell_len(reel.collapsed_text(40)) <= 40
    assert reel.collapsed_text(40).startswith("▸ thinking  hello")


def test_overflow_shifts_left_like_a_marquee() -> None:
    reel = ThinkingReel()
    text = "abcdefghijklmnopqrstuvwxyz"
    reel.push(text)
    assert reel.view_line(8) == text[:8]
    reel.tick(8)
    assert reel.view_line(8) == text[:8]
    assert reel.is_animating(8)
    reel.tick(8)
    assert reel.view_line(8) == text[2:10]
    seen = [text[:8], text[2:10]]
    for _ in range(20):
        reel.tick(8)
        seen.append(reel.view_line(8))
        if not reel.is_animating(8):
            break
    assert seen[-1] == text[-8:]
    assert all(cell_len(row) <= 8 for row in seen)
    # each step after the parked first row is the previous window shifted left
    assert seen[2] == text[4:12]
    assert _settle(reel, 8) == text[-8:]


def test_one_new_character_past_the_row_slides_the_tail_in() -> None:
    reel = ThinkingReel()
    reel.push("12345678")
    reel.tick(8)
    assert reel.view_line(8) == "12345678"
    assert not reel.is_animating(8)
    reel.push("9")
    reel.tick(8)
    assert reel.view_line(8) == "23456789"
    assert not reel.is_animating(8)


def test_line_breaks_stay_on_the_one_row() -> None:
    reel = ThinkingReel()
    reel.push("one\ntwo\nthree")
    reel.tick(40)
    assert reel.view_line(40) == "one two three"
    assert not reel.is_animating(40)
    assert "\n" not in reel.collapsed_text(40)
    narrow = ThinkingReel()
    narrow.push("one\ntwo\nthree")
    assert narrow.view_line(8) == "one two "
    assert _settle(narrow, 8) == "wo three"


def test_single_finished_line_stays_put() -> None:
    reel = ThinkingReel()
    reel.push("only line\n")
    reel.tick(40)
    assert not reel.is_animating(40)
    assert reel.view_line(40) == "only line"


def test_expand_shows_the_buffer_and_collapse_returns_to_one_row() -> None:
    reel = ThinkingReel()
    reel.push("alpha\nbeta\n")
    reel.tick(40)
    reel.expanded = True
    assert reel.expanded
    assert reel.expanded_body(20) == "alpha\nbeta"
    assert reel.header_text() == "▾ thinking"
    assert not reel.is_animating(40)
    reel.expanded = False
    assert not reel.expanded
    assert reel.view_line(40) == "alpha beta"
    assert "\n" not in reel.collapsed_text(40)


def test_commit_line_is_labeled_and_expanded_keeps_every_line() -> None:
    assert thinking_commit_lines("step one\nstep two\n", 40, expanded=False) == [
        "▸ thinking  step two"
    ]
    opened = thinking_commit_lines("alpha\nbeta\n", 40, expanded=True)
    assert opened[0] == "▾ thinking"
    assert opened[1:] == ["alpha", "beta"]


def test_summary_line_is_the_last_line_clipped_to_width() -> None:
    assert summary_line("step one\nstep two\n", 40) == "step two"
    assert summary_line("   \n", 40) == ""
    clipped = summary_line("思" * 30, 10)
    assert cell_len(clipped) <= 10
    assert clipped.endswith("…")
    assert clip_cells("abcd", 4) == "abcd"
