"""Draft editing, queued turns, command dispatch and exit gestures."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from textual import events
from textual.widgets import Input, OptionList, Static, TextArea

from _agent_tui_harness import (
    DrainSteer,
    FakeTuiSession,
    WaitCancel,
    assert_inline_card,
    banner_count,
    isolated_models_path,
    make_app,
    make_entries,
    make_grouped_app,
    make_grouped_entries,
    press_enter_and_finish,
    screen_query,
    transcript,
    transcript_lines,
    type_text,
    wait_until,
)
from _platform_checks import assert_private
from snow_agent import __version__ as snow_agent_version
from snow_agent.core import model_transport
from snow_agent.core.agent_input_history import append_input_history
from snow_agent.core.agent_loop import (
    TextDelta,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_runtime import SessionInfo, SessionSwitched
from snow_agent.core.agent_tools import FileChange, WorkspaceTools
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.commands import CHAT_COMMANDS


def test_app_builds_inline_with_banner_status_and_workspace(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, [])}
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            lines = transcript_lines(app)
            assert len(lines) == 6, lines  # 6-row Glacier Crystal banner, no hint entry
            assert any(ch in lines[0] for ch in ("▀", "▄", "█"))
            assert lines[1].endswith(f"snow-agent {snow_agent_version}")
            assert lines[3].endswith("gpt-6-luna")  # no reasoning options: no intensity
            assert lines[4].endswith("/ws")
            assert "/ commands" not in transcript(app) and "? help" not in transcript(app)
            assert app.workspace_path == app._chat.workspace == (tmp_path / "ws").resolve()
            assert app.turn_running is False
            assert app.created_sessions == [sessions[first.id]]
            status = app.query_one("#status", Static)
            assert str(status.content) == "" and status.display is False  # idle: no activity row
            assert str(app.query_one("#status-model", Static).content) == "gpt-6-luna · auto"
            workspace = str(app.query_one("#workspace", Static).content)
            assert workspace.startswith("…") and workspace.endswith("/ws")
            composer = app.query_one("#composer")
            assert composer.styles.border_top[0] == "solid"
            assert composer.styles.border_bottom[0] == "solid"
            assert str(app.query_one("#input-prompt", Static).content) == "❯"
            # inline region has no footer and no transcript widget
            assert not app.query("Footer")
            assert not app.query("#conversation")
            # the chat input holds focus
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())



def test_first_prompt_and_cancel_while_sdk_import_is_blocked(tmp_path, monkeypatch) -> None:
    from test_agent_loop import FakeAnthropicHttp, _anthropic_text_frames

    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    first, second = make_entries(tmp_path)
    started = threading.Event()
    release = threading.Event()
    imports = []

    def slow_import(protocol):
        imports.append((protocol, threading.get_ident()))
        started.set()
        assert release.wait(8)

    monkeypatch.setattr(model_transport, "_ready_sdks", set())
    monkeypatch.setattr(model_transport, "_import_sdk", slow_import)
    app = tui.AgentTuiApp(
        entries=(first, second), entry=second, tools=WorkspaceTools(tmp_path),
        config_path=isolated_models_path(tmp_path, first, second),
    )

    async def scenario() -> None:
        async with app.run_test() as pilot:
            try:
                await wait_until(started.is_set, pilot)
                assert {p for p, _ in imports} == {"anthropic"}
                box = app.query_one("#input", TextArea)
                box.insert("first prompt")
                await pilot.press("enter")
                await pilot.pause()
                assert app.turn_running and not box.text
                assert "❯ first prompt" in transcript(app)
                assert app.query_one("#status", Static).display
                assert not fake.requests
                await pilot.press("ctrl+c")
                await wait_until(lambda: not app.turn_running, pilot)
                assert not fake.requests
            finally:
                release.set()

            await wait_until(lambda: "anthropic" in model_transport._ready_sdks, pilot)
            box.insert("try again")
            await press_enter_and_finish(app, pilot)
            assert len(fake.requests) == 1
            assert "hi" in transcript(app)
            assert app._chat.switch_model(first)
            await wait_until(lambda: "openai" in model_transport._ready_sdks, pilot)
            assert imports[-1][0] == "openai"
            assert all(tid != threading.get_ident() for _, tid in imports)

    asyncio.run(scenario())


def test_enter_sends_once_shift_enter_inserts_newline_and_ctrl_j_disabled(
    tmp_path: Path,
) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TurnFinished("Hello", (FileChange("out.md", "created"),))],
            [TurnFinished("Second", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "hello task")
            await pilot.pause()
            assert box.text == "hello task"
            await press_enter_and_finish(app, pilot)
            assert session.turn_texts == ["hello task"]
            text = transcript(app)
            assert "❯ hello task" in text
            assert "Hello" in text
            assert "Changed 1 file" in text
            assert "  │ A  out.md" in text
            assert text.index("out.md") < text.index("Total time:")

            # ctrl+j, shift+enter and alt+enter each insert a newline and
            # keep the draft unsent
            await type_text(pilot, "ab")
            await pilot.press("ctrl+j")
            await pilot.press("shift+enter")
            await type_text(pilot, "cd")
            await pilot.press("alt+enter")
            await pilot.pause()
            assert box.text == "ab\n\ncd\n"
            assert session.turn_texts == ["hello task"]

            await type_text(pilot, "e")
            await press_enter_and_finish(app, pilot)
            assert session.turn_texts == ["hello task", "ab\n\ncd\ne"]
            # a turn without changes must NOT append "no files changed"
            assert "no files changed" not in transcript(app)

            await type_text(pilot, "x")
            await pilot.press("alt+enter")
            await pilot.pause()
            assert box.text == "x\n"
            box.text = ""

    asyncio.run(scenario())



def test_trailing_backslash_enter_continues_without_submit(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "line one \\")
            await pilot.press("enter")
            await pilot.pause()
            # the continuation backslash is removed and a newline inserted
            assert box.text == "line one \n", repr(box.text)
            assert session.turn_texts == []  # nothing was submitted
            await type_text(pilot, "line two")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["line one \nline two"]

    asyncio.run(scenario())



def test_blank_draft_and_whitespace_draft_send_nothing(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert session.turn_texts == []
            box.text = "   \n  "
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert session.turn_texts == []
            # the whitespace draft itself was not destroyed
            assert box.text == "   \n  "

    asyncio.run(scenario())



def test_bracketed_paste_is_plain_text_and_never_executes(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            pasted = "def f():\n    return '/x'\n/run-me"
            # a real driver forwards the paste through the app to the focus
            app.post_message(events.Paste(pasted))
            await pilot.pause()
            await pilot.pause()
            # one paste, verbatim, no send and no command execution
            assert box.text == pasted
            assert session.turn_texts == []
            assert app._input.menu_open is False
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == [pasted]

    asyncio.run(scenario())



def test_input_grows_with_content_and_keeps_wrap(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            # borderless: one display row when empty (1..8 rows by draft length)
            assert box.styles.height.value == 1  # compact start
            await type_text(pilot, "hello")
            await pilot.pause()
            strips = app.screen._compositor.render_strips()
            assert any("hello" in strip.text for strip in strips), (
                "the typed draft must be visible in the rendered screen"
            )
            box.text = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl"
            await pilot.pause()
            assert box.styles.height.value == 8  # capped growth

    asyncio.run(scenario())



def test_kill_yank_and_undo_roundtrip(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.text = "alpha beta gamma"
            box.move_cursor(box.document.end)
            await pilot.pause()
            await pilot.press("ctrl+w")  # delete word left ("gamma")
            await pilot.pause()
            assert box.text == "alpha beta "
            await pilot.press("ctrl+y")  # paste the deletion back
            await pilot.pause()
            assert box.text == "alpha beta gamma"
            # ctrl+k from mid-line deletes to the line end; undo restores it
            box.move_cursor((0, 6))
            await pilot.pause()
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert box.text == "alpha "
            await pilot.press("ctrl+underscore")  # undo
            await pilot.pause()
            assert box.text == "alpha beta gamma"
            box.move_cursor(box.document.end)
            await pilot.pause()
            await pilot.press("ctrl+u")  # delete to line start
            await pilot.pause()
            assert box.text == ""
            await pilot.press("ctrl+y")
            await pilot.pause()
            assert box.text == "alpha beta gamma"

    asyncio.run(scenario())



def test_escape_does_not_stop_running_turn_and_ctrl_c_stops(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(())],
            [TurnFinished("second answer", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            # the input stays editable while the turn runs; status mentions ctrl+c, not esc
            assert box.read_only is False
            running_status = str(app.query_one("#status", Static).content)
            assert "esc stops" not in running_status
            assert "ctrl+c" in running_status
            await type_text(pilot, "next draft")
            await pilot.pause()
            assert box.text == "next draft"

            # Esc Stop is removed: escape must NOT cancel the running turn
            await pilot.press("escape")
            await pilot.pause()
            assert app.turn_running is True
            assert session.cancel_requested is False

            # First Ctrl+C stops the running turn and opens the exit window
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.cancel_requested is True
            assert app._exit_window_open is True
            status = app.query_one("#status", Static)
            assert str(status.content) == "Turn stopped · ctrl+c again to quit"
            assert "turn cancelled." in transcript(app)
            assert transcript_lines(app)[-1].startswith("Total time: ")
            assert "no files changed" not in transcript(app)

            # Another key cancels the exit window; the next turn keeps the same session
            assert app.created_sessions == [session]
            box.text = "follow-up"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app._exit_window_open is False
            assert session.turn_texts == ["first", "follow-up"]
            assert "second answer" in transcript(app)

    asyncio.run(scenario())



def test_ctrl_c_exits_idle_chat_and_cancels_the_model_picker(
    tmp_path: Path, snow_config: Path
) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()

            # 1. Idle with draft: 1st ctrl+c clears (recallable via up) AND opens exit window
            box.text = "precious draft"
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert box.text == ""
            assert app._input.draft_history[-1] == "precious draft"
            assert app._exit_window_open is True
            assert "Press ctrl+c again to quit." in str(app.query_one("#status", Static).content)
            assert "Draft cleared · ↑ recalls it" in transcript(app)
            # Pressing up cancels the exit window and recalls the draft
            await pilot.press("up")
            await pilot.pause()
            assert app._exit_window_open is False
            assert box.text == "precious draft"

            # 2. Idle empty: 1st ctrl+c opens window, typing cancels it
            box.text = ""
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app._exit_window_open is True
            assert "Press ctrl+c again to quit." in str(app.query_one("#status", Static).content)
            await pilot.press("x")
            await pilot.pause()
            assert app._exit_window_open is False

            # The model picker's ctrl+c closes the picker and restores the draft.
            box.text = "/model"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert not screen_query(app, "#model-picker-options")
            assert app._exit_window_open is False
            assert box.has_focus

            # 4. Idle with non-empty draft: TWO consecutive ctrl+c presses exit (not three!)
            box.text = "unsent draft"
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert app._exit_window_open is True
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())



def test_ctrl_c_double_press_during_running_turn_exits_immediately(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [WaitCancel(), TurnCancelled(())],
            [TurnFinished("should not run", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "queued")
            await pilot.press("enter")
            await pilot.pause()
            # 1st ctrl+c stops turn, pauses queue and shows exit prompt
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert session.cancel_requested is True
            assert app.queue_paused is True
            assert app._exit_window_open is True
            status = app.query_one("#status", Static)
            assert str(status.content) == "Turn stopped · ctrl+c again to quit"
            # Immediate 2nd ctrl+c exits directly
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())



def test_help_modal_ctrl_c_does_not_count_toward_chat_exit(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert screen_query(app, "#help-screen")
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert not screen_query(app, "#help-screen")
            assert not app._exit_window_open
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running and app._exit_window_open
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())



def test_ctrl_d_and_explicit_exit_commands(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            # non-empty draft: ctrl+d deletes right, never exits
            box.text = "ab"
            box.move_cursor((0, 0))
            await pilot.press("ctrl+d")
            await pilot.pause()
            assert box.text == "b"
            assert app.is_running
            # /exit quits explicitly
            box.text = "/exit"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())



def test_slash_quit_and_ctrl_d_quit_when_idle_and_empty(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "/quit")
            await pilot.press("enter")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())



def test_ctrl_d_running_and_escape_idle_do_nothing(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "long task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            box.text = ""
            await pilot.press("ctrl+d")  # running: must not exit
            await pilot.pause()
            await pilot.pause()
            assert app.is_running
            assert app.turn_running
            await pilot.press("escape")  # running: escape no longer stops
            await pilot.pause()
            assert app.turn_running
            await pilot.press("ctrl+c")  # first ctrl+c stops the turn
            await wait_until(lambda: not app.turn_running, pilot)
            # idle escape cancels exit window and stays alive
            await pilot.press("escape")
            await pilot.pause()
            assert app.is_running
            assert app._exit_window_open is False

    asyncio.run(scenario())



def test_running_enter_queues_and_empty_enter_steers_the_latest(
    tmp_path: Path, monkeypatch
) -> None:
    """The first enter queues; another enter promotes the latest message.

    The steer is consumed once at the scripted safe boundary (one
    SteerInjected event, printed into the scrollback), the queue item never
    rides the running turn and starts as its own turn afterwards.
    """
    clock = iter((0.0, 134.6, 135.0, 135.2))
    monkeypatch.setattr("snow_agent.entrypoints.agent_tui.session.monotonic", clock.__next__)
    first, second = make_entries(tmp_path)
    release = asyncio.Event()
    session = FakeTuiSession(
        first,
        [
            [DrainSteer(wait=True), release, TurnFinished("one", ())],
            [TurnFinished("two", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "task one")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "queued later")
            await pilot.press("enter")
            await type_text(pilot, "steer now")
            await pilot.press("enter")
            assert [item.text for item in app.pending_queues] == ["queued later", "steer now"]
            assert not app.pending_steers
            assert "❯ steer now" not in transcript_lines(app)
            await pilot.press("enter")
            # the scripted boundary drains the steer exactly once
            await wait_until(
                lambda: "❯ steer now" in transcript_lines(app), pilot
            )
            assert app.pending_steers == ()
            # The older queued item still opens its own turn.
            await wait_until(
                lambda: [item.text for item in app.pending_queues] == ["queued later"],
                pilot,
            )
            release.set()
            # the queue item starts as its own turn after the current one
            await wait_until(
                lambda: session.turn_texts == ["task one", "queued later"], pilot
            )
            assert not app.turn_running
            assert not app.pending_items
            lines = transcript_lines(app)
            assert [line for line in lines if line.startswith("Total time:")] == [
                "Total time: 2m 14s", "Total time: <1s",
            ]
            assert lines.index("Total time: 2m 14s") < lines.index("❯ queued later")
            assert lines[-1] == "Total time: <1s"

    asyncio.run(scenario())



def test_up_recalls_queued_message_and_cancel_pauses_queue(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [WaitCancel(), TurnCancelled(())],
            [TurnFinished("resumed", ())],
            [TurnFinished("again", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "queued one")
            await pilot.press("enter")
            await pilot.pause()
            await type_text(pilot, "queued two")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("ctrl+c")  # cancel → queue paused + exit window
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.queue_paused is True
            assert app.queued_messages == ("queued one", "queued two")
            # up cancels the exit window and recalls the most recent queued message
            await pilot.press("up")
            await pilot.pause()
            assert app._exit_window_open is False
            status = str(app.query_one("#status", Static).content)
            assert "paused" in status
            assert box.text == "queued two"
            assert app.queued_messages == ("queued one",)
            box.text = "queued two edited"
            await pilot.press("enter")  # submitting resumes the queue
            await wait_until(
                lambda: session.turn_texts == ["first", "queued one", "queued two edited"],
                pilot,
            )
            assert app.queue_paused is False

    asyncio.run(scenario())



def test_failed_turn_pauses_queue_until_explicit_continue(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    release = asyncio.Event()
    session = FakeTuiSession(
        first,
        [
            [release, TurnFailed("model_auth_failed", "rejected", ("Check the key.",), ())],
            [TurnFinished("after resume", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "will fail")
            await pilot.press("enter")
            # queue while the failing turn is still busy
            await type_text(pilot, "after failure")
            await pilot.press("enter")
            await wait_until(lambda: app.queued_messages == ("after failure",), pilot)
            release.set()
            await wait_until(lambda: not app.turn_running, pilot)
            # the failure paused the queue instead of running the follow-up
            assert app.queue_paused is True
            assert app.queued_messages == ("after failure",)
            text = transcript(app)
            assert "error[model_auth_failed]" in text
            assert "Check the key." in text
            assert transcript_lines(app)[-1].startswith("Total time: ")
            # submitting a draft (or empty enter) resumes explicitly, in order
            box.text = ""
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(
                lambda: session.turn_texts == ["will fail", "after failure"], pilot
            )
            assert app.queue_paused is False

    asyncio.run(scenario())



def test_history_recall_with_draft_restore(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TurnFinished("a", ())], [TurnFinished("b", ())]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "alpha")
            await press_enter_and_finish(app, pilot)
            await type_text(pilot, "beta")
            await press_enter_and_finish(app, pilot)
            # a fresh draft that must survive the history trip
            await type_text(pilot, "current draft")
            await pilot.pause()
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "beta"
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "alpha"
            await pilot.press("down")
            await pilot.pause()
            assert box.text == "beta"
            await pilot.press("down")
            await pilot.pause()
            assert box.text == "current draft"
            # the cursor returns to the end of the restored draft
            assert box.cursor_location == (0, len("current draft"))

    asyncio.run(scenario())



def test_up_down_move_cursor_inside_multiline_draft(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.text = "one\ntwo"
            box.move_cursor(box.document.end)
            await pilot.pause()
            await pilot.press("up")
            await pilot.pause()
            assert box.cursor_location == (0, 3)  # moved inside the draft
            assert box.text == "one\ntwo"
            # at the first display row, up attempts history recall (empty
            # here): the draft and cursor position survive untouched
            await pilot.press("up")
            await pilot.pause()
            assert box.cursor_location == (0, 3)
            assert box.text == "one\ntwo"
            # down returns to the last row, still inside the draft
            await pilot.press("down")
            await pilot.pause()
            assert box.cursor_location == (1, 3)
            assert box.text == "one\ntwo"

    asyncio.run(scenario())



def test_input_history_persists_per_workspace_across_chats(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    script = [[TurnFinished("a", ())], [TurnFinished("b", ())]]

    async def send_two(app: Any) -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).focus()
            for text in ("first message", "second message"):
                await type_text(pilot, text)
                await press_enter_and_finish(app, pilot)

    session = FakeTuiSession(first, script)
    asyncio.run(send_two(make_app(tmp_path, {first.id: session}, first, second)))
    history_file = Path(os.environ["SNOW_AGENT_CONFIG_DIR"]) / "input-history.jsonl"
    assert_private(history_file, 0o600)

    # a later chat in the same workspace recalls what was sent before
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "second message"
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "first message"
            await pilot.press("down")
            await pilot.pause()
            assert box.text == "second message"
            await pilot.press("down")
            await pilot.pause()
            assert box.text == ""  # past the newest: the draft left before recalling
            # switching to another workspace brings in its own history
            other = tmp_path / "other-ws"
            append_input_history(other, "elsewhere")
            app._on_buddy_runtime_event(
                SessionSwitched(
                    None,
                    SessionInfo(
                        session_id=None, cwd=other, entry=first, thinking=None,
                        persisted=False, resumed=False, turn_count=0,
                    ),
                    None,
                    False,
                    "project",
                )
            )
            await pilot.pause()
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "elsewhere"
            await pilot.press("down")
            await pilot.pause()
            assert box.text == ""

    asyncio.run(scenario())


def test_ctrl_r_search_brings_result_and_esc_keeps_draft(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TurnFinished("a", ())], [TurnFinished("b", ())]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "unique needle")
            await press_enter_and_finish(app, pilot)
            await type_text(pilot, "other message")
            await press_enter_and_finish(app, pilot)
            for index in range(30):
                app._input.record_history(f"earlier command {index}")
            app._input.record_history("multi-line draft\nwith a second line")
            box.text = "draft to keep"
            await pilot.pause()
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert screen_query(app, "#history-search")
            assert_inline_card(app)
            options = app.screen.query_one("#history-options", OptionList)
            assert options.option_count > options.region.height
            assert str(options.options[0].prompt).startswith("❯ multi-line draft ↵ with")
            counter = app.screen.query_one("#history-search-status", Static)
            assert str(counter.content) == "1/33 · matches"
            await pilot.resize_terminal(80, 48)
            await pilot.pause()
            assert options.size.height == options.option_count
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            assert app.size.height // 2 < options.size.height < options.option_count
            await pilot.press("pagedown")
            await wait_until(lambda: options.scroll_y > 0, pilot)
            assert str(counter.content).endswith("/33 · matches")
            assert not str(counter.content).startswith("1/")
            query = app.screen.query_one("#history-query", Input)
            assert query.has_focus
            query.value = "needle"
            await pilot.pause()
            assert options.option_count == 1
            assert str(counter.content) == "1/1 · matches"
            await pilot.press("enter")  # brings the result into the input
            await pilot.pause()
            assert box.text == "unique needle"
            assert box.has_focus
            # esc keeps the draft untouched
            box.text = "draft to keep"
            await pilot.pause()
            await pilot.press("ctrl+r")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert not screen_query(app, "#history-search")
            assert box.text == "draft to keep"

    asyncio.run(scenario())



def test_slash_menu_filters_and_tab_completes(tmp_path: Path) -> None:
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
            await pilot.pause()
            await pilot.press("/")
            await pilot.pause()
            menu = app.query_one("#command-menu", Static)
            assert menu.display
            prompts = str(menu.content).splitlines()
            assert prompts[0].startswith("› /help")
            assert prompts[1].strip().startswith("/model [ID]")
            assert prompts[0].index("show commands") == prompts[1].index("pick a model")
            assert len({span.style for span in menu.content.spans}) > 1
            await type_text(pilot, "he")
            await pilot.pause()
            assert str(menu.content).split() == [
                "›", "/help", "show", "commands", "and", "key", "help",
            ]
            # tab completes the highlighted candidate
            await pilot.press("tab")
            await pilot.pause()
            assert box.text == "/help"
            # esc closes the menu and keeps the text
            await pilot.press("escape")
            await pilot.pause()
            assert menu.display is False
            assert box.text == "/help"
            # enter on the complete command opens the unified help modal
            await pilot.press("enter")
            await pilot.pause()
            assert screen_query(app, "#help-screen")
            help_texts = "\n".join(
                str(w.content) for w in app.screen.query_one("#help-screen").query(Static)
            )
            assert "/model" in help_texts
            await pilot.press("escape")
            await pilot.pause()
            assert not screen_query(app, "#help-screen")
            assert box.text == ""
            # no turn was started by the command round trip
            assert "❯" not in transcript(app)

    asyncio.run(scenario())


def test_slash_menu_scrolls_through_all_commands(tmp_path: Path) -> None:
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
            await pilot.pause()
            await pilot.press("/")
            await pilot.pause()
            menu = app.query_one("#command-menu", Static)
            visible = menu.size.height - 1
            assert 4 < visible < len(CHAT_COMMANDS)
            assert f"1–{visible} of {len(CHAT_COMMANDS)}" in str(menu.content)
            await pilot.press("up")  # wrap to the last candidate
            await pilot.pause()
            assert "› /quit" in str(menu.content)
            total = len(CHAT_COMMANDS)
            expected = f"{total - visible + 1}–{total} of {total}"
            assert expected in str(menu.content)
            await pilot.resize_terminal(80, total + 12)
            await pilot.pause()
            assert menu.size.height == total and "› /quit" in str(menu.content)
            await pilot.resize_terminal(80, 12)
            await pilot.pause()
            assert menu.size.height < visible and "› /quit" in str(menu.content)
            assert app.query_one("#context-row").region.bottom <= app.size.height
            await pilot.press("down")
            await pilot.pause()
            assert "› /help" in str(menu.content)

    asyncio.run(scenario())


def test_unknown_slash_stays_local_with_hint_and_kept_draft(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("answer", ())]])
    app = make_grouped_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "/frobnicate now")
            await pilot.press("enter")
            await pilot.pause()
            text = transcript(app)
            assert "Unknown command" in text
            assert session.turn_texts == []  # no model call
            assert box.text == "/frobnicate now"  # draft kept
            # the documented literal send: leading backslash strips to plain text
            box.text = "\\/frobnicate now"
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["/frobnicate now"]

    asyncio.run(scenario())


def test_multiline_slash_draft_is_sent_as_body(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_grouped_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.text = "/looks like a command\nbut spans lines"
            await pilot.pause()
            assert app._input.menu_open is False  # multi-line is never a command menu
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["/looks like a command\nbut spans lines"]

    asyncio.run(scenario())


def test_slash_help_lists_commands_from_single_table(tmp_path: Path) -> None:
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
            await pilot.pause()
            await type_text(pilot, "/help")
            await pilot.press("enter")
            await pilot.pause()
            assert screen_query(app, "#help-screen")
            joined = "\n".join(
                str(widget.content)
                for widget in app.screen.query_one("#help-screen").query(Static)
            )
            for cmd in CHAT_COMMANDS:
                assert cmd["usage"] in joined
            assert "shift+enter" in joined
            assert "ctrl+j" in joined
            assert "shift+tab" in joined  # Auto and Plan mode
            # the removed gestures no longer appear in the help
            assert "finished turns" not in joined
            assert "scroll transcript" not in joined
            assert "stop" not in joined.lower().split("esc", 1)[1].splitlines()[0]
            await pilot.press("escape")
            await pilot.pause()
            assert not screen_query(app, "#help-screen")
            assert box.has_focus

    asyncio.run(scenario())


def test_question_mark_opens_help_only_on_empty_draft(tmp_path: Path) -> None:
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
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert screen_query(app, "#help-screen")
            help_texts = [
                str(widget.content)
                for widget in app.screen.query_one("#help-screen").query(Static)
            ]
            assert any("enter" in text for text in help_texts)
            await pilot.press("escape")
            await pilot.pause()
            assert not screen_query(app, "#help-screen")
            # with a draft, ? is a plain character (inserted at the cursor)
            box.text = "what?"
            box.move_cursor(box.document.end)
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert box.text == "what??"
            assert not screen_query(app, "#help-screen")

    asyncio.run(scenario())


def test_clear_resets_model_context_and_reprints_the_banner(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)

    class Pool:
        """A factory that hands out a fresh session per /clear."""

        def __init__(self) -> None:
            self.created: list[FakeTuiSession] = []

        def __call__(self, entry: ModelEntry, tools: Any, thinking: Any = None) -> Any:
            session = FakeTuiSession(entry, [[TurnFinished("fresh", ())]])
            self.created.append(session)
            return session

    pool = Pool()
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=pool,
    )
    # seed the first session with a finished turn
    pool.created[0].turns = [[TurnFinished("before clear", ())]]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            old_session = pool.created[0]
            await type_text(pilot, "hello")
            await press_enter_and_finish(app, pilot)
            assert "❯ hello" in transcript(app)
            assert "before clear" in transcript(app)
            await type_text(pilot, "/clear")
            await pilot.press("enter")
            await pilot.pause()
            # the screen restarts on a fresh banner; the old turn stays in the transcript
            assert banner_count(app) == 2
            assert "model context reset" not in transcript(app)
            before, after = transcript(app).rsplit(f"snow-agent {snow_agent_version}", 1)
            assert "before clear" in before and "before clear" not in after
            assert pool.created[-1] is not old_session
            assert old_session.turn_texts == ["hello"]
            # the next turn hits the fresh session (empty protocol history)
            await type_text(pilot, "next")
            await press_enter_and_finish(app, pilot)
            assert pool.created[-1].turn_texts == ["next"]

    asyncio.run(scenario())


def test_clear_and_model_refused_while_running(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_grouped_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "/clear")
            await pilot.press("enter")
            await pilot.pause()
            assert "Stop the turn (ctrl+c)" in transcript(app)
            assert box.text == "/clear"  # the draft stays
            box.text = ""
            await pilot.pause()
            await type_text(pilot, "/model")
            await pilot.press("enter")
            await pilot.pause()
            assert not screen_query(app, "#model-picker-options")
            assert box.text == "/model"
            await pilot.press("ctrl+c")  # stop the turn
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_narrow_terminal_keeps_region_usable(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    long_ws = (
        tmp_path
        / "very-long-workspace-segment-alpha"
        / "nested-directory-beta"
        / "subproject-gamma"
    )
    long_ws.mkdir(parents=True)
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(long_ws),
        workspace=long_ws,
        session_factory=lambda entry, tools, thinking=None: FakeTuiSession(first, []),
        config_path=isolated_models_path(tmp_path, first, second),
    )

    async def scenario() -> None:
        async with app.run_test(size=(60, 18)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            status = app.query_one("#status", Static)
            workspace_label = app.query_one("#workspace", Static)
            status_model = app.query_one("#status-model", Static)
            # every region row is present, visible and the input is focused;
            # idle takes no activity row
            assert box.region.height >= 1
            assert status.display is False
            assert status_model.region.height == 1
            assert workspace_label.region.height == 1
            assert box.has_focus
            assert str(long_ws.resolve()) not in transcript(app)
            label = str(workspace_label.content)
            assert label.startswith("…")
            assert label.endswith("/subproject-gamma")
            assert cell_len(label) <= workspace_label.region.width
            # a long model id must not push the input off screen
            long_entry = second if len(second.id) > len(first.id) else first
            app._model_flow.switch_entry(long_entry, None)
            await pilot.pause()
            assert app.query_one("#input", TextArea).region.height >= 1

    asyncio.run(scenario())


# ---- steer / queue inbox: preview, promote, commands, pause ------------------------


def test_queue_view_distinguishes_steer_and_queue_and_stays_within_4_lines(
    tmp_path: Path,
) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            view = app.query_one("#queue-view", Static)
            assert view.display is False  # hidden while the inbox is empty
            await type_text(pilot, "steer item")
            await pilot.press("enter", "enter")
            await type_text(pilot, "queued item")
            await pilot.press("ctrl+n")
            await wait_until(lambda: view.display is True, pilot)
            content = str(view.content)
            assert content.splitlines() == ["steering...：steer item", "queued · queued item"]
            # three more queue items: the preview caps at 4 lines total
            for extra in ("q3", "q4", "q5"):
                await type_text(pilot, extra)
                await pilot.press("ctrl+n")
            await wait_until(lambda: "+2 more" in str(view.content), pilot)
            assert len(str(view.content).splitlines()) <= 4
            await pilot.press("ctrl+c")  # deterministic turn end
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_ctrl_p_promotes_oldest_queue_without_touching_draft(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "first q")
            await pilot.press("ctrl+n")
            await type_text(pilot, "second q")
            await pilot.press("ctrl+n")
            await wait_until(lambda: len(app.pending_queues) == 2, pilot)
            # ctrl+p promotes the oldest queue item and leaves the draft alone
            box.text = "draft in progress"
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert box.text == "draft in progress"
            assert [item.text for item in app.pending_steers] == ["first q"]
            assert [item.text for item in app.pending_queues] == ["second q"]
            # '/steer' without an argument promotes the remaining one
            box.text = ""
            await type_text(pilot, "/steer")
            await pilot.press("enter")
            await pilot.pause()
            assert [item.text for item in app.pending_steers] == ["first q", "second q"]
            assert app.pending_queues == ()
            # nothing left to promote: a short usage hint is printed instead
            await type_text(pilot, "/steer")
            await pilot.press("enter")
            await pilot.pause()
            assert any("queue one first" in line for line in transcript_lines(app))
            await pilot.press("ctrl+c")  # deterministic turn end
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_steer_and_queue_slash_commands_dispatch(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first, [[TurnFinished("ok", ())], [TurnFinished("ok2", ())]]
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            # /steer TEXT while idle starts the turn right away
            await type_text(pilot, "/steer check the docs")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["check the docs"]
            # /queue TEXT starts the next turn from the idle boundary too
            await type_text(pilot, "/queue later thing")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["check the docs", "later thing"]
            # /queue without an argument lists the (empty) pending items
            await type_text(pilot, "/queue")
            await pilot.press("enter")
            await pilot.pause()
            assert any("inbox is empty." in line for line in transcript_lines(app))

    asyncio.run(scenario())


def test_ctrl_c_keeps_pending_inbox_then_double_press_exits(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    # WaitCancel, not a timed brief: typing both drafts can outlast a short
    # sleep on a slow runner, and the turn would then consume the steer.
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "steer keep")
            await pilot.press("enter", "enter")
            await type_text(pilot, "queue keep")
            await pilot.press("ctrl+n")
            await wait_until(lambda: app.pending_items, pilot)
            await pilot.press("ctrl+c")  # stop the turn, keep both channels
            await wait_until(lambda: not app.turn_running, pilot)
            assert [item.text for item in app.pending_steers] == ["steer keep"]
            assert [item.text for item in app.pending_queues] == ["queue keep"]
            assert app.queue_paused is True
            assert app._exit_window_open is True
            # the exit prompt outranks everything; after it closes the
            # paused counts with both channels are visible
            status = str(app.query_one("#status", Static).content)
            assert status == "Turn stopped · ctrl+c again to quit"
            await pilot.press("escape")  # cancels the exit window only
            await pilot.pause()
            status = str(app.query_one("#status", Static).content)
            assert "paused (1 steer, 1 queued)" in status
            assert "ctrl+p steer" not in status  # the steer hint needs queue-only
            # the window must be re-opened and confirmed to quit; both presses
            # go in one batch so the 2s window cannot expire in between
            await pilot.press("ctrl+c", "ctrl+c")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(scenario())


def test_paused_inbox_recall_resume_and_keep_queueing(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [WaitCancel(), TurnCancelled(())],
            [TurnFinished("A", ())],
            [TurnFinished("B", ())],
            [TurnFinished("Q", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            # steer A, steer B, queue Q while the turn runs
            await type_text(pilot, "steer A")
            await pilot.press("enter")
            await type_text(pilot, "steer B")
            await pilot.press("enter")
            await type_text(pilot, "queue Q")
            await pilot.press("ctrl+n")
            await wait_until(lambda: len(app.pending_items) == 3, pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.queue_paused is True
            # up recalls the most recently submitted pending item (queue Q)
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "queue Q"
            # ctrl+n re-queues it and the pause holds
            await pilot.press("ctrl+n")
            await pilot.pause()
            assert app.queue_paused is True
            assert len(app.pending_items) == 3
            # empty enter resumes: steers go first, in FIFO order
            box.text = ""
            await pilot.press("enter")
            await wait_until(
                lambda: session.turn_texts == ["first", "steer A", "steer B", "queue Q"],
                pilot,
            )
            assert app.queue_paused is False
            assert not app.pending_items

    asyncio.run(scenario())


def test_clear_refused_with_pending_steer(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "steer pending")
            await pilot.press("enter", "enter")
            await pilot.press("ctrl+c")  # idle + paused with a pending steer
            await wait_until(lambda: not app.turn_running, pilot)
            await type_text(pilot, "/clear")
            await pilot.press("enter")
            await pilot.pause()
            assert any(
                "recall pending messages (↑)" in line for line in transcript_lines(app)
            )
            assert [item.text for item in app.pending_steers] == ["steer pending"]
            assert app.created_sessions == [session]  # the conversation was not reset

    asyncio.run(scenario())


def test_narrow_terminal_keeps_input_usable(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(38, 16)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "running task")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "steer item")
            await pilot.press("enter", "enter")
            await type_text(pilot, "queued item")
            await pilot.press("ctrl+n")
            await wait_until(lambda: app.pending_items, pilot)
            status = str(app.query_one("#status", Static).content)
            # the narrow layout drops the steer/queue hints, keeps stop
            assert "steering...：steer item" in str(app.query_one("#queue-view", Static).content)
            assert "ctrl+c stop" in status
            assert "enter steer" not in status
            assert box.region.height >= 1  # the draft input never collapses
            await pilot.press("ctrl+c")  # deterministic turn end
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())

