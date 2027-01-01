"""Integrated transcript behaviour: scripted turns through the real ChatSession.

The conversation lives in the terminal scrollback now, so assertions read the
session transcript (``app.transcript_text``, SGR stripped) instead of widget
trees: a full scripted turn in order, the final-only / tool-detail switches
(the status row reports them, the transcript does not), command notes and
errors, and the banner /clear prints for the fresh session.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    banner_count,
    make_app,
    make_entries,
    make_grouped_app,
    make_grouped_entries,
    transcript,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_background import BackgroundNotification
from snow_agent.core.agent_goal import CheckOutcome, ReviewVerdict
from snow_agent.core.agent_loop import (
    BackgroundNotificationDelivered,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_tools import FileChange
from snow_agent.entrypoints.agent_tui.status import SPINNER_FRAMES

#: Rows the page may fill on the 24-row test terminal while a turn runs: all
#: but composer (three rows), activity and context. Idle takes no activity
#: row and leaves one more to the page: ask ``app._page_budget()`` there.
_PAGE_ROWS = 24 - 5


@pytest.fixture
def turn_time(monkeypatch: pytest.MonkeyPatch) -> str:
    """Keep exact transcript rows deterministic across layout and redraw."""
    monkeypatch.setattr("snow_agent.entrypoints.agent_tui.session.monotonic", lambda: 10.0)
    return "Total time: <1s"


async def _submit(app: Any, pilot: Any, draft: str) -> None:
    """Set the draft, press enter, and wait for the turn to settle."""
    app.query_one("#input", TextArea).text = draft
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


def test_scripted_turn_streams_transcript_in_order(tmp_path: Path) -> None:
    """A full turn lands in the transcript in event order, one line each."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("[plan the search] "),
                ThinkingDelta("then read\n"),
                TextDelta("Checking the notes first.\n"),
                ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
                ToolCallFinished(
                    name="Glob",
                    call_id="c1",
                    ok=True,
                    result={"ok": True, "data": {"paths": ["a.md"]}},
                ),
                TextDelta("All done.\n```python\nprint(1)\n```\n"),
                TurnFinished(
                    "All done.\n```python\nprint(1)\n```\n",
                    (FileChange("out.md", "created"),),
                ),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "find the notes")
            lines = transcript_lines(app)
            user_index = next(i for i, line in enumerate(lines) if line == "❯ find the notes")
            body = lines[user_index:]
            # order: user block, thinking, interim text, tool row, answer+code, files
            assert body[0] == "❯ find the notes"
            assert body[1] == "▸ thinking  [plan the search] then read"
            assert "then read" in body[1]
            assert body[2] == "Checking the notes first."
            assert body[3] == "✓ Glob *.md · 1 file"
            # the fenced code renders with language cap and thin left border
            assert "╭─ python" in body
            assert "│ print(1)" in body
            assert "╰─" in body
            assert "```" not in "\n".join(body)  # fences render, never print
            files_index = next(
                i for i, line in enumerate(body) if line == "Changed 1 file"
            )
            assert body[files_index + 1] == "  │ A  out.md"
            answer_index = next(i for i, line in enumerate(body) if line == "All done.")
            assert answer_index < files_index

    asyncio.run(scenario())


def test_folded_file_summary_stays_with_the_turn_that_changed_files(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    files = tuple(FileChange(f"doc-{i}.md", "modified") for i in range(28))
    session = FakeTuiSession(first, [
        [TurnFinished("Edited.", files)],
        [TurnFinished("Nothing to do.", ())],
    ])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 60)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "edit docs")
            await _submit(app, pilot, "check status")
            for expanded in (False, True):
                if expanded:
                    await pilot.press("ctrl+o")
                earlier, current = "\n".join(page_blocks(app)).split("❯ check status")
                assert earlier.count("Changed 28 files") == 1
                assert ("doc-27.md" in earlier) == expanded
                assert "Nothing to do." in current
                assert "Changed" not in current and "doc-0.md" not in current

    asyncio.run(scenario())


def test_thinking_is_one_line_in_the_transcript_where_it_happened(tmp_path: Path) -> None:
    """Without the page (headless runs) the segment is one line, in order."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("alpha line\n"),
                ThinkingDelta("beta line\n"),
                TextDelta("Done.\n"),
                TurnFinished("Done.\n", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "think")
            lines = transcript_lines(app)
            assert any(line.startswith("▸ thinking") and "beta line" in line for line in lines)
            assert "alpha line" not in lines
            user_at = next(i for i, line in enumerate(lines) if line == "❯ think")
            think_at = next(i for i, line in enumerate(lines) if line.startswith("▸ thinking"))
            done_at = next(i for i, line in enumerate(lines) if line == "Done.")
            assert user_at < think_at < done_at

    asyncio.run(scenario())


def test_ctrl_o_opens_the_thinking_rows_on_the_page_and_the_ones_to_come(
    tmp_path: Path, turn_time: str,
) -> None:
    """ctrl+o opens every thinking row on the page; later rows arrive opened.

    The row is one line that follows the text as it arrives; opened it is the
    header over the body and counts by that real height. One taller than the
    page goes to the scrollback opened, so the page stays inside the terminal.
    Earlier turns stay on the page while they fit, and the switch itself
    prints nothing: the scrollback only ever receives conversation.
    """
    first, second = make_entries(tmp_path)
    long_trace = "".join(f"reason {number}\n" for number in range(30))
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("alpha line\n"),
                ThinkingDelta("beta line\n"),
                TextDelta("Done.\n"),
                TurnFinished("Done.\n", ()),
            ],
            [
                ThinkingDelta(long_trace),
                TextDelta("After.\n"),
                TurnFinished("After.\n", ()),
            ],
            [
                ThinkingDelta("gamma line\n"),
                TextDelta("Last.\n"),
                TurnFinished("Last.\n", ()),
            ],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        # Three folded turns fit, including their timing notes.
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "think")
            page = app.query_one("#turn-tail")
            # a block shows the rows its text prints: the blank that separates
            # it from the block before is its first row, the thinking row's too
            assert page_blocks(app) == [
                "\n❯ think",
                "\n▸ thinking  beta line",
                "\nDone.",
                f"\n{turn_time}",
            ]
            assert page.size.height == 8
            banner = transcript_lines(app)

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert page_blocks(app) == [
                "\n❯ think",
                "\n▾ thinking\n  │ alpha line\n  │ beta line",
                "\nDone.",
                f"\n{turn_time}",
            ]
            assert page.size.height == 10
            assert transcript_lines(app) == banner  # the switch printed nothing

            # the next turn pushes the page over its budget: the opened row
            # leaves where it happened, and the new trace, opened too, is
            # taller than the page on its own
            await _submit(app, pilot, "long trace")
            await pilot.pause()
            trace = [f"  │ reason {number}" for number in range(30)]
            left = ["❯ think", "▾ thinking", "  │ alpha line", "  │ beta line", "Done.", turn_time]
            assert transcript_lines(app)[-len(left + ["❯ long trace", "▾ thinking"] + trace) :] == (
                left + ["❯ long trace", "▾ thinking"] + trace
            )
            assert page_blocks(app) == ["\nAfter.", f"\n{turn_time}"]
            assert app.query_one("#turn-tail").size.height <= app._page_budget()
            # the opened row left with its separator blank and SGR styling intact
            from _agent_tui_harness import _SGR_RE

            left_chunk = next(
                c for c in app._transcript_chunks if "▾ thinking" in _SGR_RE.sub("", c)
            )
            assert "\x1b[" in left_chunk
            assert "\n\n▾ thinking\n  │ alpha line\n" in _SGR_RE.sub("", left_chunk)

            # ctrl+o again folds the entire session back (including the earlier
            # long trace); the turn that follows arrives folded too
            await pilot.press("ctrl+o")
            await pilot.pause()
            await _submit(app, pilot, "last")
            assert page_blocks(app) == [
                "\n❯ think",
                "\n▸ thinking  beta line",
                "\nDone.",
                f"\n{turn_time}",
                "\n❯ long trace",
                "\n▸ thinking  reason 29",
                "\nAfter.",
                f"\n{turn_time}",
                "\n❯ last",
                "\n▸ thinking  gamma line",
                "\nLast.",
                f"\n{turn_time}",
            ]
            assert app.query_one("#turn-tail").size.height == 24

            app._turn_tail.flush()  # what exit prints
            assert transcript_lines(app)[-6:] == [
                "After.",
                turn_time,
                "❯ last",
                "▸ thinking  gamma line",
                "Last.",
                turn_time,
            ]

    asyncio.run(scenario())


def test_ctrl_o_reopens_the_tool_rows_already_on_the_page(tmp_path: Path, turn_time: str) -> None:
    """ctrl+o is one switch for the page: a tool group shown before the press opens too.

    Nothing reaches the scrollback when the switch flips. A group leaves in
    whichever shape is showing when it goes.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
                ToolCallFinished(
                    name="Glob",
                    call_id="c1",
                    ok=True,
                    result={"ok": True, "data": {"paths": ["a.md"]}},
                ),
                TextDelta("Done.\n"),
                TurnFinished("Done.\n", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)
    tool_opened = [
        "▾ 1 step · 1 search",
        "  │ ✓ Glob *.md · 1 file",
        "  │   ├─ pattern: *.md",
        "  │   │  a.md",
        "  │   ╰─ 1 file",
    ]
    closed = [
        "\n❯ find the notes",
        "\n▾ ● Finished · 1 step  (ctrl+o)\n  │ ✓ Glob *.md · 1 file",
        "\nDone.",
        f"\n{turn_time}",
    ]
    opened = ["\n❯ find the notes", "\n" + "\n".join(tool_opened), "\nDone.", f"\n{turn_time}"]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "find the notes")
            await pilot.pause()
            assert page_blocks(app) == closed
            banner = transcript_lines(app)

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert page_blocks(app) == opened
            assert transcript_lines(app) == banner  # the switch printed nothing

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert page_blocks(app) == closed

            # the shape showing when the row leaves is the shape that lands
            await pilot.press("ctrl+o")
            await pilot.pause()
            app._turn_tail.flush()
            assert transcript_lines(app)[-len(tool_opened) - 3 :] == (
                ["❯ find the notes", *tool_opened, "Done.", turn_time]
            )

    asyncio.run(scenario())


def test_page_gives_up_its_oldest_rows_when_the_draft_grows(tmp_path: Path, turn_time: str) -> None:
    """A taller draft costs the page its oldest rows, never the status rows.

    The page may fill every row the terminal leaves to it, less what whole
    blocks leave unused: a block takes the rows its text prints, a blank
    separator included. The input growing grows the screen, and the page hands
    blocks to the scrollback until the live region fits the terminal again.
    """
    first, second = make_entries(tmp_path)
    paragraphs = [f"Note {number} line." for number in range(30)]
    answer = "\n\n".join(paragraphs) + "\n"
    session = FakeTuiSession(first, [[TextDelta(answer), TurnFinished(answer, ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "explain")
            await pilot.pause()
            tail = app.query_one("#turn-tail")
            assert tail.size.height == _PAGE_ROWS - 1
            before = transcript_lines(app)

            app.query_one("#input", TextArea).text = "one\ntwo\nthree\nfour"
            await pilot.pause()
            await pilot.pause()
            # three more draft rows: the oldest block, a blank and its line, moved out
            assert app.query_one("#input", TextArea).size.height == 4
            assert tail.size.height == _PAGE_ROWS - 3
            gone = sum(line in paragraphs for line in before)
            assert transcript_lines(app)[len(before) :] == paragraphs[gone : gone + 1]
            remaining = [*paragraphs[gone + 1 :], turn_time]
            assert page_blocks(app) == [f"\n{line}" for line in remaining]

    asyncio.run(scenario())


def test_activity_row_takes_its_row_back_from_the_page_when_it_has_something_to_say(
    tmp_path: Path,
) -> None:
    """Idle has no activity row; whatever shows it takes its row from the page.

    Output that arrives while idle may fill the row the activity row leaves
    free. The exit prompt or a running turn shows the row again and the page
    hands its oldest blocks to the scrollback at once, each once, so the live
    region still fits the terminal; the row is gone again once it has nothing
    to say.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    release = asyncio.Event()
    rows = [f"Note {number} line." for number in range(30)]

    async def scripted_turn(_draft: str, _api_key: str) -> Any:
        yield TextDelta("Working on it.\n")
        await release.wait()
        yield TurnFinished("Working on it.\n", ())

    session.run_turn = scripted_turn

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            status = app.query_one("#status", Static)
            assert status.display is False
            assert app._page_budget() == _PAGE_ROWS + 1
            # idle output fills the page, the freed row included
            app._writer.begin_turn("earlier")
            for row in rows:
                await app._writer.show_event(TextDelta(row + "\n\n"))
            await pilot.pause()
            tail = app.query_one("#turn-tail")
            assert tail.size.height == tail._lines == _PAGE_ROWS + 1
            _refuse_reprints(tail)
            before = transcript_lines(app)

            # the exit prompt takes the row first: the page gives it up at
            # once, before the taller live region is repainted
            app._exit_window_open = True
            app._update_status()
            assert status.display is True
            assert tail._lines <= app._page_budget() == _PAGE_ROWS
            await pilot.pause()
            assert tail.size.height == tail._lines
            assert app.screen.region.height <= 24
            gone = sum(line in rows for line in before)
            moved = [line for line in transcript_lines(app)[len(before) :] if line in rows]
            assert moved == rows[gone : gone + len(moved)] and len(moved) > 0
            app._exit_window_open = False
            app._update_status()
            await pilot.pause()
            assert status.display is False

            # a running turn shows the row again; the end of the turn hides it
            app.query_one("#input", TextArea).text = "go on"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running and status.display, pilot)
            await pilot.pause()
            assert app.screen.region.height <= 24

            release.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert status.display is False

    asyncio.run(scenario())


def test_live_activity_and_previews_stay_with_the_composer(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    generate, run_tool, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reply = "\n".join(f"Output line {index}." for index in range(14)) + "\n"

    async def scripted_turn(_draft: str, _api_key: str) -> Any:
        yield ThinkingDelta("a plan")
        await generate.wait()
        yield TextDelta(reply)
        await run_tool.wait()
        yield ToolCallStarted(name="Read", call_id="read")
        await finish.wait()
        yield ToolCallFinished(name="Read", call_id="read", ok=True)
        yield TurnFinished(reply, ())

    session.run_turn = scripted_turn

    async def scenario() -> None:
        async with app.run_test(size=(68, 24)) as pilot:
            app._writer.visual_thinking = True
            box = app.query_one("#input", TextArea)
            page = app.query_one("#turn-tail")
            composer = app.query_one("#composer")
            status = app.query_one("#status", Static)
            queue = app.query_one("#queue-view", Static)
            menu = app.query_one("#command-menu", Static)
            box.text = "work"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running and "thinking…" in str(status.content), pilot)
            frame = str(status.content)[0]
            assert frame in SPINNER_FRAMES
            await wait_until(lambda: str(status.content)[0] != frame, pilot)

            generate.set()
            await wait_until(
                lambda: "running…" in str(status.content) and page.size.height > 12, pilot
            )
            assert str(status.content)[0] in SPINNER_FRAMES
            box.text = "/"
            await pilot.pause()
            assert page.region.bottom <= menu.region.y
            assert menu.region.bottom == composer.region.y
            # The inline driver tracks the input cursor during render cycles,
            # so the equality converges asynchronously.
            await wait_until(lambda: app.cursor_position == box.cursor_screen_offset, pilot)
            await pilot.press("escape")

            run_tool.set()
            await wait_until(lambda: app._chat.current_tool == "Read", pilot)
            assert "running…" in str(status.content)
            await wait_until(lambda: "0:01 · " in str(status.content), pilot)
            box.text = "steer item"
            await pilot.press("enter", "enter")
            box.text = "queue item"
            await pilot.press("ctrl+n")
            await pilot.pause()
            assert str(queue.content).splitlines() == [
                "steering...：steer item", "queued · queue item",
            ]
            assert page.region.bottom == queue.region.y
            assert queue.region.bottom == composer.region.y
            box.text = "/"
            await pilot.pause()
            assert queue.region.bottom == menu.region.y
            assert menu.region.bottom == composer.region.y
            assert app.screen.region.height <= 24

            # Remove the follow-ups before releasing the running turn.
            await pilot.press("escape")
            box.text = ""
            await pilot.press("up")
            box.text = ""
            await pilot.press("up")
            box.text = ""
            finish.set()
            await wait_until(lambda: not app.turn_running, pilot)
            assert str(status.content) == "" and status.display is False
            assert app._activity_timer is None

    asyncio.run(scenario())


def _refuse_reprints(tail: Any) -> None:
    """Fail as soon as one block reaches the scrollback twice.

    A trim that waited for the DOM reprinted its oldest block forever; a
    later assertion on the transcript would never run, so the sink objects.
    """
    printed: list[str] = []
    print_chunk = tail._printer

    def printer(chunk: str) -> None:
        assert chunk not in printed, "a block reached the scrollback twice"
        printed.append(chunk)
        print_chunk(chunk)

    tail._printer = printer


def _assert_once_in_order(lines: list[str], expected: list[str]) -> None:
    assert [line for line in lines if line in expected] == expected


def page_blocks(app: Any) -> list[str]:
    """What the page shows right now: the lines of each block still on it."""
    tail = app._turn_tail
    width = tail._width()
    return ["\n".join(block.lines(width)) for block in tail._blocks]


def test_page_on_screen_is_the_page_held_within_one_pass(tmp_path: Path) -> None:
    """Every block that leaves is printed after the page gave up its rows.

    Textual measures a widget only once its own loop ran, which is never
    inside the pass that streams a reply. A page relayouted against the
    geometry from before that pass printed text above a region that did not
    shrink by as many rows, and the scrollback kept the stale frames. Each
    print here is checked against the laid-out page at that moment.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first, [[TextDelta("First answer.\n"), TurnFinished("First answer.\n", ())]]
    )
    app = make_app(tmp_path, {first.id: session}, first, second)
    rows = [f"Row {number} line." for number in range(40)]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "explain")
            app._writer.visual_thinking = True
            tail = app._turn_tail
            budget = app._page_budget()  # idle: no activity row
            laid_out: list[int] = []
            print_chunk = tail._printer

            def printer(chunk: str) -> None:
                laid_out.append(tail.size.height)
                assert tail.size.height == tail._lines <= budget
                print_chunk(chunk)

            tail._printer = printer
            app._writer.begin_turn("more")
            # one pass: no await on the event queue between the blocks
            for row in rows:
                await app._writer.show_event(TextDelta(row + "\n\n"))
            await pilot.pause()

            moved = [line for line in transcript_lines(app) if line in rows]
            assert moved == rows[: len(moved)]
            # each row left exactly once, each print against the laid-out page
            assert len(laid_out) == len(moved) + 1 > 1  # the user row left first
            assert tail.size.height == tail._lines == budget
            assert page_blocks(app) == [f"\n{row}" for row in rows[len(moved) :]]

    asyncio.run(scenario())


def test_turn_taller_than_the_page_is_trimmed_as_its_blocks_arrive(
    tmp_path: Path, turn_time: str,
) -> None:
    """A turn taller than the terminal keeps only its newest lines on the page.

    A real terminal keeps the turn on the page (``visual_thinking``) until it
    outgrows the terminal, then hands the oldest blocks to the scrollback.
    ``remove()`` only posts a message: a trim looping on ``children`` never
    saw the block leave and reprinted it until the terminal flooded and the
    page froze. Here the whole answer arrives in one pass.
    """
    first, second = make_entries(tmp_path)
    paragraphs = [f"Paragraph {number} line." for number in range(40)]
    answer = "\n\n".join(paragraphs) + "\n"
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("plan\n"),
                TextDelta(answer),
                TurnFinished(answer, ()),
            ],
            [TextDelta("Second answer.\n"), TurnFinished("Second answer.\n", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            _refuse_reprints(app._turn_tail)
            await _submit(app, pilot, "explain")
            await pilot.pause()

            lines = transcript_lines(app)
            moved = [line for line in lines if line in paragraphs]
            # the oldest paragraphs left the page in order; the rest is held
            assert moved == paragraphs[: len(moved)]
            assert 0 < len(moved) < len(paragraphs)
            assert lines.index("▸ thinking  plan") < lines.index(paragraphs[0])
            # the held part fills the rows the terminal leaves to the page,
            # less what whole blocks leave unused
            assert app.query_one("#turn-tail").size.height == _PAGE_ROWS - 1
            gone = len(moved)

            # earlier turns stay on the page while they fit: the next one only
            # pushes out as many of the oldest rows as its own rows need
            await _submit(app, pilot, "thanks")
            await pilot.pause()
            lines = transcript_lines(app)
            assert [line for line in lines if line in paragraphs] == paragraphs[: gone + 3]
            assert page_blocks(app) == [f"\n{line}" for line in paragraphs[gone + 3 :]] + [
                f"\n{turn_time}",
                "\n❯ thanks",
                "\nSecond answer.",
                f"\n{turn_time}",
            ]
            assert app.query_one("#turn-tail").size.height == _PAGE_ROWS - 1

    asyncio.run(scenario())


def test_streamed_turn_moves_oldest_blocks_into_scrollback_once(tmp_path: Path) -> None:
    """Blocks arriving one pass at a time leave the page exactly once each.

    The same trim at the other pacing: every block has settled before the
    next arrives, which is the state the real loop is in whenever the
    network delays the next delta.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first, [[TextDelta("First answer.\n"), TurnFinished("First answer.\n", ())]]
    )
    app = make_app(tmp_path, {first.id: session}, first, second)
    rows = [f"Row {number} line." for number in range(40)]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "explain")
            app._writer.visual_thinking = True
            _refuse_reprints(app._turn_tail)

            # one block per pass, each settled before the next: the state the
            # real loop is in whenever the network delays the next delta
            app._writer.begin_turn("more")
            await pilot.pause()
            for row in rows:
                await app._writer.show_event(TextDelta(row + "\n\n"))
                await pilot.pause()
                moved = [line for line in transcript_lines(app) if line in rows]
                assert moved == rows[: len(moved)]
                assert app.query_one("#turn-tail").size.height <= app._page_budget()
            await app._writer.show_event(TurnFinished("", ()))
            assert 0 < len([line for line in transcript_lines(app) if line in rows]) < len(rows)

            # what exit prints: the rest of the page, once each, in order
            app._turn_tail.flush()
            _assert_once_in_order(transcript_lines(app), rows)
            assert page_blocks(app) == []

    asyncio.run(scenario())


#: The collapsed thinking row's header; the text window follows it.
_THINKING_HEADER = "▸ thinking  "


class _FakeClock:
    """Time that only moves when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _thinking_row(app: Any) -> tuple[str, list[bool]]:
    """The open thinking row on the page, and per cell whether it is drawn dim."""
    content = app.query_one("#turn-tail").content
    plain = content.plain
    start = plain.index(_THINKING_HEADER)
    end = plain.find("\n", start)
    row = plain[start : end if end >= 0 else None]
    dim = [False] * len(row)
    for span in content.spans:
        if isinstance(span.style, str) or span.style is None or not span.style.dim:
            continue
        for index in range(max(span.start, start), min(span.end, start + len(row))):
            dim[index - start] = True
    return row, dim


def test_open_thinking_row_follows_the_tail_of_its_last_line(tmp_path: Path) -> None:
    """The row is the tail of the last non-empty line; nothing moves without new text.

    The page owns the clock now that the row is not a widget of its own, and
    holds none while the row is at rest. The window is cut to the columns the
    row really shows, wide characters whole, and lines up again when the
    terminal changes width.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    line = "abcdefghij" * 5
    grown = line + "KLMN中"  # one wide character at the end of the line

    async def scenario() -> None:
        async with app.run_test(size=(40, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app._writer.begin_turn("think")
            page = app.query_one("#turn-tail")
            window = 40 - 1 - len(_THINKING_HEADER)  # a live row spares the last column

            await app._writer.show_event(ThinkingDelta(line))
            await pilot.pause()
            height = page.size.height
            row, dim = _thinking_row(app)
            assert row == _THINKING_HEADER + line[-window:]
            # wider than the row: both edges of the window fade, the header never does
            assert dim == [False] * len(_THINKING_HEADER) + [True, True] + [False] * (
                window - 4
            ) + [True, True]
            assert page.size.height == height > 0 and page._timer is None

            # the same line grows: the newest cells at once, then nothing moves.
            # The window is the last 27 cells: 26 characters, the wide one whole.
            await app._writer.show_event(ThinkingDelta("KLMN中"))
            await pilot.pause()
            await pilot.pause(0.3)
            assert _thinking_row(app)[0] == _THINKING_HEADER + grown[-(window - 1) :]
            assert page.size.height == height and page._timer is None

            # a narrower terminal lines the same text up on fewer columns
            await pilot.resize_terminal(24, 24)
            await pilot.pause()
            await pilot.pause()
            narrow = 24 - 1 - len(_THINKING_HEADER)
            assert _thinking_row(app)[0] == _THINKING_HEADER + grown[-(narrow - 1) :]
            assert page.size.height == height

            # the segment ends on its last line, which is what the scrollback keeps
            await app._writer.show_event(ThinkingDelta("\n中 end"))
            await pilot.pause(0.5)
            assert _thinking_row(app)[0] == _THINKING_HEADER + "中 end"
            assert page._timer is None
            app._turn_tail.flush()
            assert transcript_lines(app)[-1] == "▸ thinking  中 end"

    asyncio.run(scenario())


def test_thinking_line_replace_plays_once_then_holds(tmp_path: Path) -> None:
    """A replace takes 300ms in the row's one line, then the line stays 800ms.

    Lines that arrive while one plays or during the stay only keep the newest:
    when the row is free again one replace goes straight to it. The page runs
    the clock and lets go of it as soon as nothing is left to play.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    clock = _FakeClock()
    header = _THINKING_HEADER

    async def scenario() -> None:
        async with app.run_test(size=(40, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app._writer.begin_turn("think")
            page = app.query_one("#turn-tail")
            await app._writer.show_event(ThinkingDelta("one"))
            await pilot.pause()
            page._open.reel.clock = clock
            height = page.size.height
            start = clock.now
            scrollback = transcript_lines(app)
            plain = len(header)

            async def show(text: str) -> None:
                await app._writer.show_event(ThinkingDelta(text))
                await pilot.pause()

            async def at(seconds: float) -> tuple[str, bool, list[bool]]:
                """The row at that moment of the replace: text, clock held, dim cells."""
                clock.now = start + seconds
                page._tick()
                await pilot.pause()
                row, dim = _thinking_row(app)
                assert page.size.height == height
                return row, page._timer is not None, dim

            # the first line was on the row at once; the second one replaces it
            await show("\ntwo")
            row, ticking, dim = await at(0)
            assert row == header + "one" and ticking and dim == [False] * len(row)
            row, ticking, dim = await at(0.09)  # the old line on its way out
            assert row == header + "one" and ticking
            assert dim == [False] * plain + [True] * 3
            await show("\nthree")  # arrives mid-replace: kept, never played
            row, ticking, _ = await at(0.12)  # the new one coming in
            assert row == header + "two" and ticking
            await show("\nfour")  # newer still: three is dropped
            row, ticking, dim = await at(0.3)
            assert row == header + "two" and dim == [False] * len(row)
            assert ticking  # four is waiting out the stay
            row, ticking, _ = await at(1.09)
            assert row == header + "two" and ticking
            row, ticking, _ = await at(1.1)  # the stay is over: a replace starts
            assert row == header + "two" and ticking
            row, ticking, dim = await at(1.22)
            assert row == header + "four" and ticking
            assert dim == [False] * plain + [True] * 4
            row, ticking, dim = await at(1.4)
            assert row == header + "four" and dim == [False] * len(row)
            assert not ticking and page._timer is None
            # the whole replace stayed on the page: the scrollback saw nothing
            assert transcript_lines(app) == scrollback

    asyncio.run(scenario())


def test_thinking_replace_ends_with_the_turn_the_view_and_the_page(tmp_path: Path) -> None:
    """No clock outlives the row's replace: each way a segment can end stops it.

    A replace cut short leaves the newest line on the row, so nothing shown
    is lost and no timer is left running.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    header = _THINKING_HEADER

    async def scenario() -> None:
        async with app.run_test(size=(40, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            page = app.query_one("#turn-tail")

            async def replace_in_flight() -> None:
                """A new segment whose second line is replacing the first."""
                clock = _FakeClock()
                await app._writer.show_event(ThinkingDelta("one"))
                await pilot.pause()
                page._open.reel.clock = clock
                await app._writer.show_event(ThinkingDelta("\ntwo"))
                await pilot.pause()
                assert page._timer is not None

            # the turn ends
            app._writer.begin_turn("end")
            await replace_in_flight()
            await app._writer.show_event(TurnFinished("Done.\n", ()))
            await pilot.pause()
            assert page._timer is None
            assert page_blocks(app)[-2:] == [f"\n{header}two", "\nDone."]

            # ctrl+c: the cancelled turn's segment closes on its newest line
            app._writer.begin_turn("cancel")
            await replace_in_flight()
            await app._writer.show_event(ThinkingDelta("\nthree"))
            await app._writer.show_event(TurnCancelled(()))
            await pilot.pause()
            assert page._timer is None
            assert page_blocks(app)[-2:] == [f"\n{header}three", "\nturn cancelled."]

            # ctrl+o opens the body mid-replace; closing it lands on the last line
            app._writer.begin_turn("view")
            await replace_in_flight()
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert page._timer is None
            assert page_blocks(app)[-1] == "\n▾ thinking\n  │ one\n  │ two"
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert page_blocks(app)[-1] == f"\n{header}two" and page._timer is None

            # the page is reset for a new screen
            app._writer.begin_turn("reset")
            await replace_in_flight()
            app._turn_tail.flush()
            assert page._timer is None
            assert transcript_lines(app)[-1] == f"{header}two"

    asyncio.run(scenario())


def test_cursor_parks_on_the_input_after_the_page_changes(tmp_path: Path) -> None:
    """A page that grew or shrank leaves the terminal cursor on the input row.

    ``App.cursor_position`` aims the frame's cursor and only the input's own
    key events update it; after the page reshaped below a finished turn or
    ctrl+o, the stale aim would sit mid-page, where the IME candidate window
    follows it.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[ThinkingDelta("plan\n"), TextDelta("Done.\n"), TurnFinished("Done.\n", ())]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "think")
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            # the turn moved the input up; the cursor aim moved with it
            assert app.cursor_position == box.cursor_screen_offset

            # ctrl+o opens the thinking row: the page grows, the input moves
            await pilot.press("ctrl+o")
            await pilot.pause()
            await pilot.pause()
            assert app.cursor_position == box.cursor_screen_offset

    asyncio.run(scenario())


def test_narrower_terminal_folds_the_page_and_keeps_it_inside(tmp_path: Path) -> None:
    """A narrower terminal folds the rows held; the page gives up what no longer fits.

    The writer wraps later text at the new width. Rows already on the page are
    longer than the terminal now: each counts by the rows it occupies, so the
    page still fits and the oldest blocks leave first, in the folded rows the
    page showed.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    rows = [f"Row {number:02d} " + "x" * 62 for number in range(8)]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app._writer.begin_turn("wide")
            for row in rows:
                await app._writer.show_event(TextDelta(row + "\n\n"))
            await pilot.pause()
            assert page_blocks(app) == ["\n❯ wide", *[f"\n{row}" for row in rows]]

            await pilot.resize_terminal(40, 24)
            await pilot.pause()
            await pilot.pause()
            tail = app.query_one("#turn-tail")
            # The oldest blocks left the way the page showed them: the
            # scrollback breaks each row where the live page did.
            scrolled = transcript_lines(app)
            for row in rows[:2]:
                fold = scrolled.index(row[:39])
                assert scrolled[fold : fold + 2] == [row[:39], row[39:]]
            assert not any(row in scrolled for row in rows)
            # The renderer reserves the last cell. Its glyph must start
            # the continuation row and survive the round trip.
            blocks = page_blocks(app)
            assert blocks == [f"\n{row[:39]}\n{row[39:]}" for row in rows[2:]]
            assert [block.replace("\n", "") for block in blocks] == rows[2:]
            assert tail.size.height == tail._lines == _PAGE_ROWS - 1

    asyncio.run(scenario())


def test_failed_turn_prints_error_block_with_next_steps_and_files(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Glob", call_id="c1"),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=False, error_code="invalid_params"
                ),
                TurnFailed(
                    "model_auth_failed",
                    "The endpoint rejected the credentials.",
                    ("Check the key file.",),
                    (FileChange("a.md", "modified"),),
                ),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "task")
            lines = transcript_lines(app)
            assert "● Glob · invalid_params" in lines
            error_index = next(
                i
                for i, line in enumerate(lines)
                if line.startswith("error[model_auth_failed]: The endpoint rejected")
            )
            assert lines[error_index + 1] == "  next: Check the key file."
            assert lines.index("● Glob · invalid_params") < error_index
            assert lines.index("Changed 1 file") > error_index
            assert lines[lines.index("Changed 1 file") + 1] == "  │ M  a.md"

    asyncio.run(scenario())


def test_cancelled_turn_prints_note_and_stays_alive(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TextDelta("part"), WaitCancel(), TurnCancelled(())]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "long task"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("ctrl+c")  # stop; the exit window opens, app stays alive
            await wait_until(lambda: not app.turn_running, pilot)
            lines = transcript_lines(app)
            assert "❯ long task" in lines
            assert "turn cancelled." in lines
            assert app._exit_window_open

    asyncio.run(scenario())


def test_final_only_and_tool_detail_apply_to_later_output_only(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("plan one\n"),
                ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=True, result={"ok": True, "data": {}}
                ),
                TurnFinished("First answer", ()),
            ],
            [
                ThinkingDelta("plan two\n"),
                ToolCallStarted(name="Glob", call_id="c2"),
                ToolCallFinished(name="Glob", call_id="c2", ok=True),
                TurnFinished("Second answer", ()),
            ],
            [
                ThinkingDelta("plan three\n"),
                ToolCallStarted(name="Read", call_id="c3", arguments={"path": "a.md"}),
                ToolCallFinished(
                    name="Read",
                    call_id="c3",
                    ok=True,
                    result={"ok": True, "data": {"path": "a.md", "bytes": 3}},
                ),
                TurnFinished("Third answer", ()),
            ],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "one")
            lines = transcript_lines(app)
            assert any("plan one" in line for line in lines)
            assert "✓ Glob *.md · ok" in lines

            # ctrl+t: final-only affects later turns; earlier output is immutable.
            # The switch prints nothing: the status row alone reports it.
            before = transcript_lines(app)
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert transcript_lines(app) == before
            assert str(app.query_one("#status-model", Static).content) == (
                "gpt-6-luna · auto · final-only"
            )
            await _submit(app, pilot, "two")
            lines = transcript_lines(app)
            assert "Second answer" in lines
            assert "plan two" not in lines
            assert lines.count("✓ Glob *.md · ok") == 1  # only the first turn's tool row
            assert "✓ Glob · ok" not in lines
            assert "❯ two" in lines

            # /view (the slash form) switches back
            await _submit(app, pilot, "/view")
            assert str(app.query_one("#status-model", Static).content) == "gpt-6-luna · auto"

            # ctrl+o: tool detail lands on the tool rows that follow
            before = transcript_lines(app)
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert transcript_lines(app) == before
            assert str(app.query_one("#status-model", Static).content) == (
                "gpt-6-luna · auto · tool-detail"
            )
            await _submit(app, pilot, "three")
            lines = transcript_lines(app)
            assert "✓ Read a.md · 3 B" in lines
            assert "  ├─ path: a.md" in lines
            assert "  ├─ bytes: 3" in lines
            assert "  ╰─ ok" in lines
            assert sum(1 for line in lines if line.startswith("  ├─ path:")) == 1
            before = transcript_lines(app)
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert str(app.query_one("#status-model", Static).content) == "gpt-6-luna · auto"
            assert transcript_lines(app) == before

    asyncio.run(scenario())


def test_page_keys_move_the_draft_cursor_and_never_print(tmp_path: Path) -> None:
    """pageup/pagedown/ctrl+end fall through to the TextArea cursor; the
    transcript (which the terminal scrolls) is untouched."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.text = "one\ntwo\nthree\nfour"
            box.move_cursor(box.document.end)
            await pilot.pause()
            before = len(transcript_lines(app))
            await pilot.press("pageup")
            await pilot.pause()
            assert box.cursor_location[0] == 0  # moved inside the draft
            await pilot.press("pagedown")
            await pilot.pause()
            assert box.cursor_location[0] > 0  # back down a page
            await pilot.press("ctrl+end")
            await pilot.pause()
            # ctrl+end is whatever the TextArea makes of it (no transcript
            # scrolling anymore): it must not submit or print
            assert session.turn_texts == []
            assert len(transcript_lines(app)) == before  # nothing was printed

    asyncio.run(scenario())


def test_command_notes_and_errors_land_in_transcript(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            # unknown command error keeps the draft and explains recovery
            await type_text(pilot, "/frobnicate")
            await pilot.press("enter")
            await pilot.pause()
            assert any(
                "Unknown command '/frobnicate'" in line for line in transcript_lines(app)
            )
            assert box.text == "/frobnicate"
            # /model with an unknown id reports the error and keeps the model
            box.text = ""
            await pilot.pause()
            await type_text(pilot, "/model does-not-exist")
            await pilot.press("enter")
            await pilot.pause()
            assert any(
                "/model: no model id 'does-not-exist'" in line
                for line in transcript_lines(app)
            )
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


def test_clear_reprints_the_banner_and_next_turn_uses_reset_context(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    created: list[FakeTuiSession] = []

    def factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
        session = FakeTuiSession(entry, [[TurnFinished("fresh", ())]])
        created.append(session)
        return session

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = make_grouped_app(tmp_path, {first.id: factory(first, None)}, first, second)
    app._chat.runtime._state.session_factory = factory  # /clear rebuilds through this factory

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            old_session = app.created_sessions[0]
            await _submit(app, pilot, "hello")
            await _submit(app, pilot, "/clear")
            # the screen restarts on the banner again, with no divider line
            assert banner_count(app) == 2
            assert "model context reset" not in transcript(app)
            assert app._chat.runtime._state.binding.session is not old_session
            # the next turn runs against the fresh session
            await _submit(app, pilot, "next")
            assert created[-1].turn_texts == ["next"]

    asyncio.run(scenario())


@pytest.mark.parametrize("final_only", [False, True])
@pytest.mark.parametrize("response", [
    ThinkingDelta("checking"),
    TextDelta("partial"),
    ToolCallStarted("Glob", "c1", {"pattern": "*.md"}),
])
def test_steer_settles_on_first_model_output(
    tmp_path: Path, response: Any, final_only: bool
) -> None:
    from _agent_tui_harness import DrainSteer
    from snow_agent.core.agent_events import TransportRetry

    first, second = make_entries(tmp_path)
    respond, finish = asyncio.Event(), asyncio.Event()
    steps = [
        DrainSteer(wait=True), ThinkingDelta(""), TextDelta(" \n"), TransportRetry(),
        respond, response, finish,
    ]
    if isinstance(response, ToolCallStarted):
        steps.append(ToolCallFinished("Glob", "c1", True))
    steps.append(TurnFinished("done", ()))
    session = FakeTuiSession(first, [steps])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            app._writer.visual_thinking = True
            app._writer.final_only = final_only
            app._chat.submit("start")
            await wait_until(lambda: app.turn_running, pilot)
            app._chat.submit_steer("pivot")
            app._chat.submit_queue("next")
            status = app.query_one("#status", Static)
            await wait_until(lambda: "steering...：pivot" in str(app._turn_tail.content), pilot)
            assert "enter steer" not in str(status.content)

            respond.set()
            await wait_until(lambda: "❯ pivot" in str(app._turn_tail.content), pilot)
            assert "steering..." not in str(app._turn_tail.content)
            assert "enter steer" in str(status.content)
            await pilot.press("up")
            finish.set()
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_steer_injection_prints_in_timeline_order(tmp_path: Path) -> None:
    """The steer block lands after the finished tool rows, before the answer."""
    from _agent_tui_harness import DrainSteer

    show_reply, finish = asyncio.Event(), asyncio.Event()
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                TextDelta("checking files.\n"),
                ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=True, result={"ok": True, "data": {}}
                ),
                DrainSteer(wait=True),
                TextDelta("pivot"),
                show_reply,
                TextDelta(" done.\n\n"),
                finish,
                TurnFinished("pivot done.\n\n", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "find the notes"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            # steer mid-turn while the scripted tool rows stream by
            await type_text(pilot, "look in notes/")
            await pilot.press("enter", "enter")
            await wait_until(
                lambda: "❯ look in notes/" in transcript_lines(app), pilot
            )
            await wait_until(lambda: app._chat.streaming_text, pilot)
            await type_text(pilot, "next question")
            await pilot.press("enter")
            status = app.query_one("#status", Static)
            assert "enter steer" in str(status.content)
            assert "pivot" not in transcript(app)

            show_reply.set()
            await wait_until(lambda: "pivot done." in transcript_lines(app), pilot)
            assert "enter steer" in str(status.content)
            await pilot.press("up")  # recall the queued follow-up before the turn ends
            finish.set()
            await wait_until(lambda: not app.turn_running, pilot)
            lines = transcript_lines(app)
            order = [
                lines.index("checking files."),
                lines.index("✓ Glob *.md · ok"),
                lines.index("❯ look in notes/"),
                lines.index("pivot done."),
            ]
            assert order == sorted(order)
            assert not app.pending_items

    asyncio.run(scenario())


def test_inbox_logs_never_carry_steer_text(tmp_path: Path) -> None:
    """Inbox events log counts and delivery only, never the submitted text."""
    import logging

    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("snow_agent")
    handler = Capture()
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:

        async def scenario() -> None:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                app.query_one("#input", TextArea).text = "SECRET-STEER-CONTENT"
                await pilot.press("enter")
                await wait_until(lambda: not app.turn_running, pilot)

        asyncio.run(scenario())
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)

    log_text = "\n".join(record.getMessage() for record in records)
    assert "agent_inbox_enqueued" in log_text
    assert "agent_turn_end" in log_text
    assert "SECRET-STEER-CONTENT" not in log_text


def test_live_page_preserves_colors_blank_lines_and_native_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocks still on the live page keep full colors, syntax highlighting,
    italic thinking and blank separators, and match scrollback on commit."""
    from rich.color import ColorType

    monkeypatch.delenv("NO_COLOR", raising=False)
    from rich.text import Text

    first, second = make_entries(tmp_path)
    answer = "# Summary\n\nUse `foo()`:\n\n```python\ndef hi():\n    return 1\n```\n"
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("checking files\n"),
                ToolCallStarted(name="Read", call_id="c1", arguments={"path": "a.py"}),
                ToolCallFinished(
                    name="Read",
                    call_id="c1",
                    ok=True,
                    result={"ok": True, "data": {"path": "a.py", "bytes": 10}},
                ),
                TextDelta(answer),
                TurnFinished(answer, (FileChange("a.py", "modified"),)),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "inspect a.py")
            await pilot.pause()

            tail = app.query_one("#turn-tail")
            content = tail.content
            assert isinstance(content, Text)
            plain = content.plain
            # Blank lines and structure are intact while still on the live page
            assert (
                "\n❯ inspect a.py\n\n▾ ● Finished · 1 step  checking files  (ctrl+o)\n"
                "  │ ✓ Read a.py · 10 B\n"
            ) in plain
            assert (
                "\nSummary\n\nUse foo():\n\n╭─ python\n│ def hi():\n│     return 1\n╰─\n"
                in plain
            )
            assert "Changed 1 file\n  │ M  a.py" in plain
            # Styles (accent user prompt, bold group header, syntax colors) survive on page
            assert content.spans, "TurnTail stripped all styles from the live page"
            assert any(
                getattr(span.style, "bold", False)
                and getattr(span.style, "color", None) is not None
                for span in content.spans
            )
            # Expanding via ctrl+o reveals styled italic thinking and full Read details
            await pilot.press("ctrl+o")
            await pilot.pause()
            expanded = tail.content
            assert isinstance(expanded, Text)
            assert "▾ thinking" in expanded.plain and "checking files" in expanded.plain
            assert "✓ Read a.py · 10 B" in expanded.plain
            assert any(
                isinstance(span.style, object) and getattr(span.style, "italic", False)
                for span in expanded.spans
            )
            # Native terminal background: no hardcoded dark/blue-black background slabs
            for strip in app.screen._compositor.render_strips():
                for seg in strip._segments:
                    if seg.style and seg.style.bgcolor is not None:
                        assert seg.style.bgcolor.type == ColorType.DEFAULT, (
                            f"unexpected non-default background {seg.style.bgcolor!r}"
                            f" on {seg.text!r}"
                        )

            # Flushing into scrollback preserves SGR on every block including thinking
            before_count = len(app._transcript_chunks)
            app._turn_tail.flush()
            committed = "".join(app._transcript_chunks[before_count:])
            assert "\x1b[" in committed
            for needle in (
                "❯ inspect a.py", "▾ thinking", "✓ Read a.py · 10 B", "def hi():", "  │ M  a.py",
            ):
                assert needle in transcript(app)

    asyncio.run(scenario())


def _running_frame(app: Any, label: str) -> str | None:
    # Read the widget's last update without re-rendering the group from the clock.
    page = str(app._turn_tail.content)
    return next((frame for frame in SPINNER_FRAMES if f"  │ {frame} {label} …" in page), None)


def test_live_page_running_tool_converges_and_ctrl_o_toggles_diff_and_bash(tmp_path: Path) -> None:
    """A running tool appears immediately inside the live activity group, converges in
    place on finish and keeps both tool rows. ctrl+o toggles Bash output and Edit diffs."""
    first, second = make_entries(tmp_path)
    gate = asyncio.Event()

    class GatedSession(FakeTuiSession):
        async def run_turn(self, text: str, api_key: str):
            yield ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest -q"})
            await gate.wait()
            yield ToolCallFinished(
                name="Bash",
                call_id="b1",
                ok=True,
                duration_ms=1200,
                result={"ok": True, "data": {"exit_code": 0, "stdout": "3 passed\n", "stderr": ""}},
            )
            yield ToolCallStarted(
                name="Edit",
                call_id="e1",
                arguments={"path": "app.py", "old_text": "x = 1\n", "new_text": "x = 2\ny = 3\n"},
            )
            yield ToolCallFinished(
                name="Edit",
                call_id="e1",
                ok=True,
                result={"ok": True, "data": {"path": "app.py", "bytes": 12, "change": "modified"}},
            )
            yield TurnFinished("All green.", (FileChange("app.py", "modified"),))

    session = GatedSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "fix and test"
            await pilot.press("enter")
            label = "Bash pytest -q"
            await wait_until(lambda: _running_frame(app, label), pilot)
            # In-progress row is visible immediately under the live group header
            live_blocks = page_blocks(app)
            assert live_blocks[0] == "\n❯ fix and test"
            assert "Running · 1 step" in live_blocks[1]
            frame = _running_frame(app, label)
            await wait_until(lambda: _running_frame(app, label) not in (None, frame), pilot)

            gate.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()

            # Converged in place: keep both results in call order without repeating them.
            compact = page_blocks(app)
            assert "Bash pytest -q …" not in str(app._turn_tail.content)
            assert app._turn_tail._timer is None
            group_block = compact[1]
            assert "Finished · 2 steps · 1.2s" in group_block
            assert group_block.splitlines()[2:] == [
                "  │ ✓ Bash pytest -q · exit 0 · 1.2s",
                "  │ ✓ Edit app.py · +2 -1",
            ]

            # ctrl+o expands both Bash stdout and Edit line-numbered diff live
            await pilot.press("ctrl+o")
            await pilot.pause()
            expanded_text = "\n".join(page_blocks(app))
            assert "✓ Bash pytest -q · exit 0 · 1.2s" in expanded_text
            assert "├─ stdout:" in expanded_text and "3 passed" in expanded_text
            assert "✓ Edit app.py · +2 -1" in expanded_text
            assert (
                "1 - x = 1" in expanded_text and "1 + x = 2" in expanded_text
                and "2 + y = 3" in expanded_text
            )

            # Second ctrl+o collapses both back to the compact grouped summary
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed_text = "\n".join(page_blocks(app))
            assert "3 passed" not in collapsed_text
            assert "1 - x = 1" not in collapsed_text
            assert page_blocks(app)[1] == group_block

    asyncio.run(scenario())


def test_live_page_group_keeps_running_between_tool_batches(tmp_path: Path) -> None:
    """A batch has returned and the model thinks or stays silent: with no call in
    flight the group header keeps its spinner and clock until the answer, and
    settles with the turn."""
    first, second = make_entries(tmp_path)
    thinking, answer = asyncio.Event(), asyncio.Event()

    class GatedSession(FakeTuiSession):
        async def run_turn(self, text: str, api_key: str):
            yield ToolCallStarted(name="Read", call_id="r1", arguments={"file_path": "a.py"})
            yield ToolCallFinished(
                name="Read",
                call_id="r1",
                ok=True,
                result={"ok": True, "data": {"path": "a.py", "bytes": 10}},
            )
            await thinking.wait()
            yield ThinkingDelta("planning the edit\n")
            await answer.wait()
            yield TurnFinished("Done.", ())

    session = GatedSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    def header() -> list[str]:
        # Read the widget's last update without re-rendering the group from the clock.
        line = next(
            part for part in str(app._turn_tail.content).splitlines() if part.startswith("▾ ")
        )
        return line.split()

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "edit a.py"
            await pilot.press("enter")
            page = app.query_one("#turn-tail")
            await wait_until(lambda: "✓ Read a.py" in str(page.content), pilot)

            # Nothing is in flight and nothing arrives: the header still runs.
            frame = header()[1]
            assert frame in SPINNER_FRAMES and header()[2] == "Running"
            assert page._timer is not None
            await wait_until(lambda: header()[1] != frame, pilot)
            await wait_until(lambda: header()[-1].endswith("ms"), pilot)

            # The model thinks: the preview follows the open segment as before.
            thinking.set()
            await wait_until(lambda: header()[-3:] == ["planning", "the", "edit"], pilot)
            assert header()[1] in SPINNER_FRAMES and header()[2] == "Running"

            answer.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert page._timer is None
            lines = page_blocks(app)[1].splitlines()
            head = next(line for line in lines if line.startswith("▾ "))
            assert head.startswith("▾ ● Finished · 1 step")
            assert head.endswith("planning the edit  (ctrl+o)")
            assert lines[-1] == "  │ ✓ Read a.py · 10 B"

    asyncio.run(scenario())


def test_live_page_goal_rows_spin_until_they_settle(tmp_path: Path) -> None:
    """A Goal check or review row is a running call like any other: its mark turns
    on the page for as long as the command runs, with the page clock running for
    it alone, and the settled row takes a fixed icon. A non-zero exit closes with
    the filled mark, never the hollow circle that reads as a call still waiting."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    clock = _FakeClock()
    check = "check [1/2] pytest -q"

    def shown() -> str:
        return "\n".join(page_blocks(app))

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app._writer.begin_turn("goal")
            page = app._turn_tail

            # No group and no thinking row: the check row keeps the clock alone.
            clock.now = 1000.0
            app._writer.goal_check_started(1, 1, 2, "pytest -q")
            await pilot.pause()
            assert page._timer is not None
            row = page._blocks[-1]
            row.clock, row.running_since = clock, 1000.0
            page._tick()
            await pilot.pause()
            assert f"\n⠋ {check} …" in shown()
            clock.now = 1000.12
            page._tick()
            await pilot.pause()
            assert f"\n⠙ {check} …" in shown()
            # Leaving the page while running keeps the frame it showed.
            committed = Text.from_ansi(row.commit(100)).plain
            assert committed.splitlines()[-1].startswith("⠙ ") and "◌" not in committed

            # The result settles the row in place and lets the clock go.
            app._writer.goal_check_result(
                1,
                2,
                CheckOutcome(
                    command="pytest -q",
                    exit_code=1,
                    timed_out=False,
                    passed=False,
                    duration_ms=1200,
                    stdout_excerpt="",
                    stderr_excerpt="boom\n",
                    truncated=False,
                ),
            )
            await pilot.pause()
            assert page._timer is None
            assert f"\n✗ {check} · exit 1 · 1.2s" in shown()
            assert not any(f"\n{frame} " in shown() for frame in SPINNER_FRAMES)

            # The reviewer row spins the same way until its verdict lands.
            app._writer.goal_review_started(1, "reviewer")
            await pilot.pause()
            assert page._timer is not None
            row = page._blocks[-1]
            row.clock, row.running_since = clock, 1000.0
            clock.now = 1000.24
            page._tick()
            await pilot.pause()
            assert "\n⠹ review verifying workspace …" in shown()
            app._writer.goal_review_verdict(
                1, ReviewVerdict(verdict="continue", summary="keep going")
            )
            await pilot.pause()
            assert page._timer is None
            assert "\n● review [continue] · keep going" in shown()

    asyncio.run(scenario())


def test_live_page_handoff_row_turns_until_its_command_completes(tmp_path: Path) -> None:
    """A call that handed its command to the background keeps turning with the run:
    the command is still running. Its completion row settles the group, so the
    handoff row goes static with it and the scrollback keeps the handoff mark."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    label = "Bash pytest -q · backgrounded [bg-1]"

    def turning() -> bool:
        page = str(app._turn_tail.content)
        return any(f"{frame} {label}" in page for frame in SPINNER_FRAMES)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app._writer.begin_turn("run tests")
            await app._writer.show_event(
                ToolCallStarted(name="Bash", call_id="c1", arguments={"command": "pytest -q"})
            )
            await app._writer.show_event(
                ToolCallFinished(
                    name="Bash",
                    call_id="c1",
                    ok=True,
                    duration_ms=30000,
                    result={
                        "ok": True,
                        "data": {
                            "backgrounded": True,
                            "command_id": "bg-1",
                            "pid": 4321,
                            "status": "running",
                            "stdout": "",
                            "stderr": "",
                            "truncated": False,
                        },
                    },
                )
            )
            await pilot.pause()
            # The command runs on: its row turns under the still running header.
            assert app._turn_tail._timer is not None
            await wait_until(turning, pilot)
            assert f"⟳ {label}" not in str(app._turn_tail.content)

            await app._writer.show_event(
                BackgroundNotificationDelivered(
                    notifications=(
                        BackgroundNotification(
                            command_id="bg-1",
                            command="pytest -q",
                            pid=4321,
                            exit_code=0,
                            stdout="",
                            stderr="",
                            timed_out=False,
                            truncated=False,
                            note=None,
                            duration_ms=62000,
                            seq=1,
                        ),
                    )
                )
            )
            await pilot.pause()
            page = "\n".join(page_blocks(app))
            assert f"⟳ {label} · 30.0s" in page
            assert "\n✓ Bash [bg-1] pytest -q · exit 0 · 1m 2s" in page
            assert not turning() and app._turn_tail._timer is None

    asyncio.run(scenario())
    """Interrupting a running tool replaces its in-progress row in place with cancelled."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "sleep 30"}),
                WaitCancel(),
                TurnCancelled(()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "sleep now"
            await pilot.press("enter")
            await wait_until(lambda: _running_frame(app, "Bash sleep 30"), pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            blocks = page_blocks(app)
            assert "Bash sleep 30 …" not in str(app._turn_tail.content)
            assert app._turn_tail._timer is None
            assert any("⊘ Bash sleep 30 · cancelled" in block for block in blocks)
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert any("⊘ Bash sleep 30 · cancelled" in block for block in page_blocks(app))

    asyncio.run(scenario())


def test_final_only_in_chat_hides_every_tool_that_reported_a_result(tmp_path: Path) -> None:
    """ctrl+t keeps the answer and what was cut short: a failed edit and a non-zero
    exit are results the model handled, so they go the way of successful work."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Read", call_id="r1", arguments={"path": "ok.py"}),
                ToolCallFinished(
                    name="Read",
                    call_id="r1",
                    ok=True,
                    result={
                        "ok": True,
                        "data": {"path": "ok.py", "lines": [{"line": 1, "text": "x"}]},
                    },
                ),
                ToolCallStarted(
                    name="Edit",
                    call_id="e1",
                    arguments={"path": "ok.py", "old_text": "missing", "new_text": "new"},
                ),
                ToolCallFinished(
                    name="Edit",
                    call_id="e1",
                    ok=False,
                    error_code="old_text_not_found",
                    result={
                        "ok": False,
                        "error": {
                            "code": "old_text_not_found",
                            "message": "old_text was not found",
                        },
                    },
                ),
                ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest"}),
                ToolCallFinished(
                    name="Bash",
                    call_id="b1",
                    ok=True,
                    result={
                        "ok": True,
                        "data": {"exit_code": 1, "stdout": "", "stderr": "1 failed\n"},
                    },
                ),
                ToolCallStarted(name="Bash", call_id="b2", arguments={"command": "sleep 1000"}),
                ToolCallFinished(
                    name="Bash",
                    call_id="b2",
                    ok=True,
                    result={
                        "ok": True,
                        "data": {"exit_code": -15, "stdout": "", "stderr": "", "timed_out": True},
                    },
                ),
                TurnFinished("Could not complete cleanly.", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+t")
            await _submit(app, pilot, "edit and test")
            text = transcript(app)
            assert "✓ Read ok.py" not in text
            assert "Edit ok.py" not in text and "old_text was not found" not in text
            assert "Bash pytest" not in text and "1 failed" not in text
            assert "⊘ Bash sleep 1000 · timed out" in text
            assert "Could not complete cleanly." in text

    asyncio.run(scenario())


def test_overlapping_calls_finish_out_of_order_then_cancel(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    release = asyncio.Event()
    session = FakeTuiSession(first, [[
        ToolCallStarted("Read", "a", {"file_path": "first.txt"}),
        ToolCallStarted("Glob", "b", {"pattern": "*.py"}),
        ToolCallStarted("Read", "c", {"file_path": "last.txt"}),
        release,
        ToolCallFinished("Glob", "b", True, result={"ok": True, "data": {"paths": ["a.py"]}}),
        WaitCancel(),
        TurnCancelled(()),
    ]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "inspect"
            await pilot.press("enter")
            await wait_until(lambda: app._chat.current_tool == "Read, Glob, Read", pilot)
            release.set()
            await wait_until(lambda: app._chat.current_tool == "Read, Read", pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app._chat.current_tool is None
            await pilot.press("ctrl+o")
            await pilot.pause()
            page = "\n".join(page_blocks(app))
            calls = [
                "⊘ Read first.txt · cancelled",
                "✓ Glob *.py · 1 file",
                "⊘ Read last.txt · cancelled",
            ]
            assert all(page.count(label) == 1 for label in calls)
            assert page.index(calls[0]) < page.index(calls[1]) < page.index(calls[2])
            assert not any(frame in page for frame in SPINNER_FRAMES)

    asyncio.run(scenario())
