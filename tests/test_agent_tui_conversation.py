"""Streaming transcript, tool details, view modes and selection."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from textual import events
from textual.widgets import Markdown, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    static_texts,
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
from snow_agent.entrypoints.agent_tui.conversation import (
    TOOL_DETAIL_DISPLAY_BYTES,
    TOOL_RESULT_DISPLAY_BYTES,
)


def test_tool_events_and_turn_failed_render_next_steps(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Glob", call_id="c1"),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=False, error_code="path_not_allowed"
                ),
                TurnFailed(
                    "model_auth_failed",
                    "The endpoint rejected the credentials.",
                    ("Check the key file.",),
                    created_files=("a.md",),
                ),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            activities = static_texts(app, ".activity")
            assert any("→ Glob" in text for text in activities)
            assert any("→ Glob failed (path_not_allowed)" in text for text in activities)
            errors = static_texts(app, ".error")
            assert any(
                "error[model_auth_failed]" in text and "Check the key file." in text
                for text in errors
            )
            assert any("files: a.md" in text for text in static_texts(app, ".note"))

    asyncio.run(scenario())



def test_scroll_follow_pauses_and_ctrl_end_returns(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            conv = app.query_one("#conversation")
            await pilot.pause()
            for index in range(40):
                app._conversation.post_line(f"line {index}", "note")
            await pilot.pause()
            await pilot.pause()
            assert app._conversation.following is True
            assert conv.scroll_offset.y == conv.max_scroll_y
            await pilot.press("pageup")
            await pilot.pause()
            await pilot.pause()
            assert conv.scroll_offset.y < conv.max_scroll_y
            assert app._conversation.following is False
            # new output while reading: no scroll steal, unread hint shows
            app._conversation.post_line("new event", "note")
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            assert conv.scroll_offset.y < conv.max_scroll_y
            assert app._conversation.unread >= 1
            assert "↓" in str(app.query_one("#status", Static).content)
            await pilot.press("ctrl+end")
            await pilot.pause()
            await pilot.pause()
            assert app._conversation.following is True
            assert app._conversation.unread == 0
            assert box.text == ""  # the draft was never touched

    asyncio.run(scenario())



def _turn_children(app: Any) -> Any:
    """The active (latest) turn block's children, in DOM order."""
    return app._conversation.children[-1].children



def _has_class(widget: Any, name: str) -> bool:
    return name in widget.classes



def test_thinking_streams_into_block_before_answer(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("[step one] "),
                ThinkingDelta("step two"),
                TextDelta("Answer "),
                TextDelta("text"),
                TurnFinished("Answer text", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            thinking = app.query(".thinking")
            assert len(thinking) == 1
            # markup=False keeps bracketed reasoning text verbatim
            assert str(thinking[0].content) == "[step one] step two"
            answers = app.query(".assistant-msg")
            assert len(answers) == 1
            assert "Answer text" in answers[0].source
            # true event order: the thinking block precedes the answer
            children = _turn_children(app)
            order = [name for c in children for name in c.classes]
            assert order.index("thinking") < order.index("assistant-msg")

    asyncio.run(scenario())



def test_no_thinking_event_mounts_no_thinking_block(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("plain", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert len(app.query(".thinking")) == 0

    asyncio.run(scenario())



def test_turn_orders_interim_text_tool_row_then_final_answer(tmp_path: Path) -> None:
    """Per-request blocks grow in true order; pre-tool text is interim."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                TextDelta("Checking the notes"),
                ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
                ToolCallFinished(
                    name="Glob",
                    call_id="c1",
                    ok=True,
                    result={"ok": True, "data": {"paths": ["a.md"], "truncated": False}},
                ),
                TextDelta("All found"),
                TurnFinished("All found", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            children = _turn_children(app)
            order = [name for c in children for name in c.classes]
            assert order.index("assistant-interim") < order.index("activity")
            assert order.index("activity") < order.index("assistant-msg")
            interim = app.query(".assistant-interim")
            assert len(interim) == 1
            assert "Checking the notes" in interim[0].source
            assert not _has_class(interim[0], "assistant-msg")
            answers = app.query(".assistant-msg")
            assert len(answers) == 1
            assert "All found" in answers[0].source
            activities = static_texts(app, ".activity")
            assert activities == ["→ Glob ok"]

    asyncio.run(scenario())



def test_textless_failed_turn_leaves_no_markdown(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Glob", call_id="c1"),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=False, error_code="not_found"
                ),
                TurnFailed("model_auth_failed", "rejected", ("Check the key.",), ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            # no streamed or final text: no empty placeholder Markdown block
            assert len(app.query(Markdown)) == 0
            assert any(
                "error[model_auth_failed]" in text for text in static_texts(app, ".error")
            )

    asyncio.run(scenario())



def test_tool_detail_expand_collapse_roundtrip(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(
                    name="Write",
                    call_id="c1",
                    arguments={"path": "out.md", "content": "hi"},
                ),
                ToolCallFinished(
                    name="Write",
                    call_id="c1",
                    ok=True,
                    result={"ok": True, "data": {"path": "out.md", "bytes": 2}},
                ),
                TurnFinished("done", ("out.md",)),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            # collapsed by default: single-line contract, detail hidden
            assert static_texts(app, ".activity") == ["→ Write ok"]
            detail = app.query(".tool-detail")[0]
            assert detail.display is False
            # mouse click expands in place with args and result summary
            row = app.query(".activity")[0]
            await pilot.click(row)
            await pilot.pause()
            assert detail.display is True
            text = str(detail.content)
            assert "tool: Write" in text
            assert '"path": "out.md"' in text
            assert "result: ok path=out.md bytes=2" in text
            # second click collapses again
            await pilot.click(row)
            await pilot.pause()
            assert detail.display is False
            # third click: no recorded data was lost by the roundtrip
            await pilot.click(row)
            await pilot.pause()
            assert str(detail.content) == text
            # keyboard: focus plus enter toggles as well
            row.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert detail.display is False
            await pilot.press("enter")
            await pilot.pause()
            assert detail.display is True

    asyncio.run(scenario())



def test_tool_detail_shows_error_code_and_message_on_failure(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(
                    name="Read", call_id="c1", arguments={"path": "notes/x.md"}
                ),
                ToolCallFinished(
                    name="Read",
                    call_id="c1",
                    ok=False,
                    error_code="not_found",
                    result={
                        "ok": False,
                        "error": {
                            "code": "not_found",
                            "message": "Path 'notes/x.md' does not exist in the workspace.",
                        },
                    },
                ),
                TurnFinished("ok", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert static_texts(app, ".activity") == ["→ Read failed (not_found)"]
            row = app.query(".activity")[0]
            await pilot.click(row)
            await pilot.pause()
            text = str(app.query(".tool-detail")[0].content)
            assert "error[not_found]" in text
            assert "does not exist in the workspace" in text

    asyncio.run(scenario())



def test_tool_detail_shows_raw_args_for_invalid_params(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Write", call_id="c1", raw_args="{oops"),
                ToolCallFinished(
                    name="Write",
                    call_id="c1",
                    ok=False,
                    error_code="invalid_params",
                    result={
                        "ok": False,
                        "error": {
                            "code": "invalid_params",
                            "message": "Tool arguments were not valid JSON;"
                            " resend the call with a JSON object.",
                        },
                    },
                ),
                TurnFinished("ok", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.click(app.query(".activity")[0])
            await pilot.pause()
            text = str(app.query(".tool-detail")[0].content)
            assert "args (invalid JSON): {oops" in text
            assert "error[invalid_params]" in text

    asyncio.run(scenario())



def test_tool_detail_byte_limit_marks_truncation(tmp_path: Path) -> None:
    assert TOOL_DETAIL_DISPLAY_BYTES == 4096
    assert TOOL_RESULT_DISPLAY_BYTES == 4096
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                # oversized arguments hit the args display cap; the envelope
                # itself already carries the 64 KiB truncation marker
                ToolCallStarted(
                    name="Write",
                    call_id="c1",
                    arguments={"path": "out.md", "content": "x" * 10000},
                ),
                ToolCallFinished(
                    name="Write",
                    call_id="c1",
                    ok=True,
                    result={
                        "ok": True,
                        "data": "y" * 10000,
                        "truncated": True,
                        "note": "Tool result truncated at the 65536-byte limit.",
                    },
                ),
                # an oversized error message hits the result display cap
                ToolCallStarted(name="Read", call_id="c2", arguments={"path": "a.md"}),
                ToolCallFinished(
                    name="Read",
                    call_id="c2",
                    ok=False,
                    error_code="io_error",
                    result={
                        "ok": False,
                        "error": {"code": "io_error", "message": "z" * 10000},
                    },
                ),
                TurnFinished("done", ("out.md",)),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.click(app.query(".activity")[0])
            await pilot.pause()
            text = str(app.query(".tool-detail")[0].content)
            # the oversized argument JSON was clipped with the marker, and
            # the envelope's own truncated flag plus note travel with it
            assert "…[truncated]" in text
            assert "note: Tool result truncated at the 65536-byte limit." in text
            assert "truncated" in text
            # collapse the first detail so the second row is on screen again
            await pilot.click(app.query(".activity")[0])
            await pilot.pause()
            await pilot.click(app.query(".activity")[1])
            await pilot.pause()
            text = str(app.query(".tool-detail")[1].content)
            # the oversized error message was clipped at the result cap
            assert "…[truncated]" in text
            assert "error[io_error]" in text

    asyncio.run(scenario())



def _collapse_script() -> list[list[Any]]:
    """Three turns: tools ok, thinking + failed tool, and a failed turn."""
    return [
        [
            ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}),
            ToolCallFinished(
                name="Glob",
                call_id="c1",
                ok=True,
                result={"ok": True, "data": {"paths": ["a.md"], "truncated": False}},
            ),
            TurnFinished("First answer", ()),
        ],
        [
            ThinkingDelta("considering"),
            ToolCallStarted(name="Write", call_id="c2", arguments={"path": "b.md", "content": "x"}),
            ToolCallFinished(
                name="Write",
                call_id="c2",
                ok=False,
                error_code="already_exists",
                result={
                    "ok": False,
                    "error": {"code": "already_exists", "message": "Target b.md exists."},
                },
            ),
            TurnFinished("Second answer", ()),
        ],
        [
            TurnFailed("model_auth_failed", "rejected", ("Check the key.",), ()),
        ],
    ]



def test_finished_turns_collapse_and_expand_with_summary(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, _collapse_script())
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            for draft in ("one", "two", "three"):
                box.text = draft
                await pilot.press("enter")
                await wait_until(lambda: not app.turn_running, pilot)
            assert len(app._conversation._turns) == 3
            # expanded by default: no summary blocks yet
            assert len(app.query(".turn-summary")) == 3
            assert all(
                widget.display is False for widget in app.query(".turn-summary")
            )

            await pilot.press("ctrl+o")
            await pilot.pause()
            # process blocks hidden across all finished turns
            for widget in app.query(".thinking"):
                assert widget.display is False
            for widget in app.query(".activity"):
                assert widget.display is False
            for widget in app.query(".assistant-msg"):
                assert widget.display is False
            # summaries show reply preview plus tool statistics
            summaries = [str(w.content) for w in app.query(".turn-summary")]
            assert summaries[0] == "▸ First answer · 1 tool (1 ok)"
            assert summaries[1] == "▸ Second answer · 1 tool (1 failed)"
            assert summaries[2].startswith("▸ failed (model_auth_failed)")
            assert all(w.display is True for w in app.query(".turn-summary"))
            # error blocks never hide, even collapsed
            assert all(w.display is True for w in app.query(".error"))

            # clicking one summary expands exactly that turn
            first_summary = app.query(".turn-summary")[0]
            await pilot.click(first_summary)
            await pilot.pause()
            first_turn = app._conversation._turns[0]
            assert first_turn.collapsed is False
            assert all(
                w.display is True for w in first_turn.container.query(".activity")
            )
            assert app._conversation._turns[1].collapsed is True

            # ctrl+o again expands everything back, content intact
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert all(turn.collapsed is False for turn in app._conversation._turns)
            assert all(w.display is True for w in app.query(".activity"))
            assert all(w.display is True for w in app.query(".assistant-msg"))
            assert all(w.display is False for w in app.query(".turn-summary"))
            assert "folded" not in str(app.query_one("#header", Static).content)


def test_keyboard_shift_tab_focuses_activity_and_esc_returns_to_input(tmp_path: Path) -> None:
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
                    result={"ok": True, "data": {"paths": ["a.md"], "truncated": False}},
                ),
                TurnFinished("done", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "check"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert box.has_focus
            await pilot.press("shift+tab")
            await pilot.pause()
            row = app.query(".activity")[0]
            assert row.has_focus
            await pilot.press("enter")
            await pilot.pause()
            assert app.query(".tool-detail")[0].display is True
            await pilot.press("escape")
            await pilot.pause()
            assert box.has_focus

    asyncio.run(scenario())


def test_running_turn_never_collapses(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TurnFinished("past", ())],
            [
                ToolCallStarted(name="Glob", call_id="c1"),
                WaitCancel(),
                TurnCancelled(created_files=()),
            ],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "done first"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            box.text = "running now"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("ctrl+o")
            await pilot.pause()
            # the previous turn collapsed, the running one stays full
            assert app._conversation._turns[0].collapsed is True
            assert app._conversation._turns[1].collapsed is False
            for widget in app._conversation._turns[1].container.query(".activity"):
                assert widget.display is True
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            # the cancelled turn completed expanded
            assert app._conversation._turns[1].collapsed is False

    asyncio.run(scenario())



def test_final_only_mode_hides_process_and_keeps_outcomes(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, _collapse_script())
    session.turns.append([TurnFinished("Fourth answer", ())])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            for draft in ("one", "two", "three"):
                box.text = draft
                await pilot.press("enter")
                await wait_until(lambda: not app.turn_running, pilot)
            header = app.query_one("#header", Static)
            assert "final-only" not in str(header.content)

            await pilot.press("ctrl+t")
            await pilot.pause()
            assert "final-only" in str(header.content)
            for widget in app.query(".thinking"):
                assert widget.display is False
            for widget in app.query(".activity"):
                assert widget.display is False
            for widget in app.query(".turn-summary"):
                assert widget.display is False
            for widget in app.query(".assistant-msg"):
                assert widget.display is True
            for widget in app.query(".note"):
                assert widget.display is True
            # errors never hide in any view mode
            assert all(w.display is True for w in app.query(".error"))

            # the session keeps running normally in final-only view
            box.text = "four"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["one", "two", "three", "four"]
            fourth = app._conversation._turns[3]
            assert fourth.final_reply == "Fourth answer"
            assert fourth.container.query(".assistant-msg")[0].display is True

            # /view toggles back and every block is restored
            box.text = "/view"
            await pilot.press("enter")
            await pilot.pause()
            assert "final-only" not in str(header.content)
            assert all(w.display is True for w in app.query(".activity"))
            assert all(w.display is True for w in app.query(".assistant-msg"))
            assert all(w.display is False for w in app.query(".turn-summary"))

            # collapse plus final-only: outcomes visible, no summary, no process
            await pilot.press("ctrl+o")
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert all(w.display is False for w in app.query(".activity"))
            assert all(w.display is True for w in app.query(".assistant-msg"))
            assert all(w.display is True for w in app.query(".note"))
            assert all(w.display is False for w in app.query(".turn-summary"))

    asyncio.run(scenario())



def test_view_toggle_via_slash_command_and_footer_help(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("a", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "/view"
            await pilot.press("enter")
            await pilot.pause()
            assert "final-only" in str(app.query_one("#header", Static).content)
            box.text = "/view"
            await pilot.press("enter")
            await pilot.pause()
            assert "final-only" not in str(app.query_one("#header", Static).content)
            # /help opens the unified help modal listing commands and keys from shared tables
            box.text = "/help"
            await pilot.press("enter")
            await pilot.pause()
            joined = "\n".join(
                str(widget.content)
                for widget in app.screen.query_one("#help-screen").query(Static)
            )
            assert "/view" in joined
            assert "ctrl+t" in joined
            assert "ctrl+o" in joined

    asyncio.run(scenario())



def test_click_on_detached_markdown_block_does_not_crash(tmp_path: Path) -> None:
    """A MouseDown on a paragraph detached from the DOM but still mapped by the
    compositor must not crash the TUI (textual 8.2.8, upstream #6643).

    Streaming rebuilds the answer Markdown with ``update()``, which removes all
    old paragraph blocks and mounts new ones; until the compositor refreshes
    its spatial map it still returns the detached paragraphs, and the upstream
    selection-start path used to dereference ``container.region`` on their
    ``None`` parent. The stale click must be a no-op, and selection on live
    blocks must keep working afterwards.
    """
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            conversation = app.query_one("#conversation")
            markdown = Markdown("", classes="assistant-msg")
            await conversation.mount(markdown)
            await markdown.update("hello world\n\nsecond paragraph here")
            await pilot.pause()
            screen = app.screen
            paragraph = next(
                block
                for block in markdown.children
                if type(block).__name__ == "MarkdownParagraph"
            )
            region = screen._compositor.find_widget(paragraph).region
            x, y = region.offset.x + 2, region.offset.y

            # The next streaming delta swaps the document again: the old blocks
            # detach while the compositor map still points at them. No pilot
            # pause between the swap and the click - that is the crash window.
            await markdown.update("totally different content\n\nand another line")
            stale_widget, _ = screen._compositor.get_widget_and_offset_at(x, y)
            assert stale_widget is paragraph
            assert stale_widget.parent is None and not stale_widget.is_attached

            event = events.MouseDown(
                widget=screen,
                x=x,
                y=y,
                delta_x=0,
                delta_y=0,
                screen_x=x,
                screen_y=y,
                button=1,
                shift=False,
                meta=False,
                ctrl=False,
            )
            # Dispatched synchronously inside the crash window: without the
            # screen guard this raises the upstream AttributeError on a None
            # parent; with it the stale click is a no-op.
            screen._forward_event(event)
            # Still inside the window: the screen-level hit test filtered the
            # detached block out, so the selection-start path never saw the
            # None parent and nothing got selected.
            assert screen.get_widget_and_offset_at(x, y) == (None, None)
            assert screen._select_state is None
            await pilot.pause()

            # After the compositor refreshes, the same point hits a live block
            # and clicking starts a selection on it as before.
            live_widget, _ = screen.get_widget_and_offset_at(x, y)
            assert live_widget is not None and live_widget.is_attached
            await pilot.mouse_down(offset=(x, y))
            state = screen._select_state
            assert state is not None
            assert state.start.content_widget is not None
            assert state.start.content_widget.is_attached
            await pilot.mouse_up(offset=(x, y))

    asyncio.run(scenario())



def test_drag_select_on_live_markdown_still_copies(tmp_path: Path) -> None:
    """The guard must not degrade text selection: a drag over live answer text
    still produces a selection the screen can copy from."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            conversation = app.query_one("#conversation")
            markdown = Markdown("", classes="assistant-msg")
            await conversation.mount(markdown)
            await markdown.update("hello world\n\nsecond paragraph here")
            await pilot.pause()
            screen = app.screen
            paragraph = next(
                block
                for block in markdown.children
                if type(block).__name__ == "MarkdownParagraph"
            )
            region = screen._compositor.find_widget(paragraph).region
            x, y = region.offset.x + 2, region.offset.y
            await pilot.mouse_down(offset=(x, y))
            await pilot.hover(offset=(x + 5, y))
            await pilot.mouse_up(offset=(x + 5, y))
            selected = screen.get_selected_text()
            assert selected is not None
            # Any contiguous drag within the first line selects a slice of it
            # (the content offset includes the paragraph's inner gutter).
            assert selected in "hello world"
            await pilot.click(offset=(2, 22))  # clears the selection again
            await pilot.pause()
            assert screen.get_selected_text() is None

    asyncio.run(scenario())

