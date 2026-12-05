"""Integrated transcript behaviour: scripted turns through the real ChatSession.

The conversation lives in the terminal scrollback now, so assertions read the
session transcript (``app.transcript_text``, SGR stripped) instead of widget
trees: a full scripted turn in order, the final-only / tool-detail toggles
affecting later output only, command notes and errors, and the /clear divider.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from textual.widgets import Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    make_grouped_app,
    make_grouped_entries,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_tools import FileChange
from snow_agent.entrypoints.agent_tui.thinking_row import ThinkingRow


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
            assert body[3] == "→ Glob ok"
            # the fenced code renders as a block (rich gives it a 1-space pad)
            assert any(line.lstrip() == "print(1)" for line in body)
            assert "```" not in "\n".join(body)  # fences render, never print
            files_index = next(
                i for i, line in enumerate(body) if line == "files: out.md (created)"
            )
            answer_index = next(i for i, line in enumerate(body) if line == "All done.")
            assert answer_index < files_index

    asyncio.run(scenario())


def test_thinking_stays_one_line_until_the_header_opens(tmp_path: Path) -> None:
    """The segment stays one row in order; clicking the header opens and folds it."""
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
            row = app.query_one(ThinkingRow)
            assert row.display is True
            assert row.expanded is False
            assert row.size.height == 1
            await pilot.click(row)
            await pilot.pause()
            assert row.expanded is True
            opened = str(row.content)
            assert "alpha line" in opened
            assert "beta line" in opened
            assert row.size.height > 1
            await pilot.click(row, offset=(1, 1))
            await pilot.pause()
            assert row.expanded is True  # only the header line folds it
            await pilot.click(row, offset=(1, 0))
            await pilot.pause()
            assert row.expanded is False
            assert row.size.height == 1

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
            assert "→ Glob failed (invalid_params)" in lines
            error_index = next(
                i
                for i, line in enumerate(lines)
                if line.startswith("error[model_auth_failed]: The endpoint rejected")
            )
            assert lines[error_index + 1] == "  next: Check the key file."
            assert lines.index("→ Glob failed (invalid_params)") < error_index
            assert lines.index("files: a.md (modified)") > error_index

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
            assert "→ Glob ok" in lines

            # ctrl+t: final-only affects later turns; earlier output is immutable
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert (
                "final-only on: later turns print only answers, errors and changed files."
                in transcript_lines(app)
            )
            assert str(app.query_one("#status-model", Static).content) == (
                "gpt-6-luna · final-only"
            )
            await _submit(app, pilot, "two")
            lines = transcript_lines(app)
            assert "Second answer" in lines
            assert "plan two" not in lines
            assert lines.count("→ Glob ok") == 1  # only the first turn's tool row
            assert "❯ two" in lines

            # /view (the slash form) switches back
            await _submit(app, pilot, "/view")
            assert str(app.query_one("#status-model", Static).content) == "gpt-6-luna"
            assert "final-only off." in transcript_lines(app)

            # ctrl+o: tool detail affects later tool rows only
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert (
                "tool detail on: tool rows print their arguments and result summary."
                in transcript_lines(app)
            )
            assert str(app.query_one("#status-model", Static).content) == (
                "gpt-6-luna · tool-detail"
            )
            await _submit(app, pilot, "three")
            lines = transcript_lines(app)
            assert "→ Read ok" in lines
            assert "  tool: Read" in lines
            assert '    "path": "a.md"' in lines  # args JSON, indented under the row
            assert "  result: ok path=a.md bytes=3" in lines
            assert sum(1 for line in lines if line.startswith("  tool:")) == 1
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert str(app.query_one("#status-model", Static).content) == "gpt-6-luna"
            assert "tool detail off." in transcript_lines(app)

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
                "unknown command '/frobnicate'" in line for line in transcript_lines(app)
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


def test_clear_prints_divider_and_next_turn_uses_reset_context(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    created: list[FakeTuiSession] = []

    def factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
        session = FakeTuiSession(entry, [[TurnFinished("fresh", ())]])
        created.append(session)
        return session

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = make_grouped_app(tmp_path, {first.id: factory(first, None)}, first, second)
    app._chat._session_factory = factory  # /clear rebuilds through this factory

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            old_session = app.session
            await _submit(app, pilot, "hello")
            await _submit(app, pilot, "/clear")
            pad = app._writer.width - len("── conversation cleared · model context reset ")
            assert (
                "── conversation cleared · model context reset " + "─" * pad
            ) in transcript_lines(app)
            assert app.session is not old_session
            # the next turn runs against the fresh session
            await _submit(app, pilot, "next")
            assert created[-1].turn_texts == ["next"]

    asyncio.run(scenario())


def test_steer_injection_prints_in_timeline_order(tmp_path: Path) -> None:
    """The steer block lands after the finished tool rows, before the answer."""
    from _agent_tui_harness import DrainSteer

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
                TextDelta("pivot done.\n"),
                TurnFinished("pivot done.\n", ()),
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
            await pilot.press("enter")
            await wait_until(
                lambda: "↳ steer: look in notes/" in transcript_lines(app), pilot
            )
            await wait_until(lambda: not app.turn_running, pilot)
            lines = transcript_lines(app)
            order = [
                lines.index("checking files."),
                lines.index("→ Glob ok"),
                lines.index("↳ steer: look in notes/"),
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
