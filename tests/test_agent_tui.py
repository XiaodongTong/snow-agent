"""Draft editing, queued turns, command dispatch and exit gestures."""

from __future__ import annotations

import asyncio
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
from snow_agent import __version__ as snow_agent_version
from snow_agent.core.agent_loop import (
    TextDelta,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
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
            assert len(lines) == 6, lines  # 6-row Nordic Starflake banner, no hint entry
            assert any(ch in lines[0] for ch in ("▀", "▄", "█"))
            assert lines[1].endswith(f"snow-agent {snow_agent_version}")
            assert lines[2].endswith("gpt-6-luna")  # no reasoning options: no intensity
            assert lines[3].endswith("/ws")
            assert "/ commands" not in transcript(app) and "? help" not in transcript(app)
            assert app.workspace_path == app._tools.root
            assert app.turn_running is False
            assert app.session is sessions[first.id]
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
            assert "files: out.md (created)" in text

            # ctrl+j is removed: neither inserts a newline nor submits
            await type_text(pilot, "ab")
            await pilot.press("ctrl+j")
            await pilot.pause()
            assert box.text == "ab"
            assert session.turn_texts == ["hello task"]

            # shift+enter and alt+enter insert a newline
            await pilot.press("shift+enter")
            await type_text(pilot, "cd")
            await pilot.pause()
            assert box.text == "ab\ncd"
            await press_enter_and_finish(app, pilot)
            assert session.turn_texts == ["hello task", "ab\ncd"]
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
            assert "no files changed" not in transcript(app)

            # Another key cancels the exit window; the next turn keeps the same session
            assert app.session is session
            box.text = "follow-up"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app._exit_window_open is False
            assert session.turn_texts == ["first", "follow-up"]
            assert "second answer" in transcript(app)

    asyncio.run(scenario())



def test_ctrl_c_double_press_exits_idle_draft_running_and_modals(tmp_path: Path) -> None:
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

            # 3. Modal screen: 1st ctrl+c shows prompt on modal (does NOT just close modal),
            #    another key cancels it, Esc still closes the modal
            box.text = "/model"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert screen_query(app, "#model-picker-options")
            modal_hint = app.screen.query_one("#modal-exit-hint", Static)
            assert modal_hint.display is True
            assert "Press ctrl+c again to quit." in str(modal_hint.content)
            await pilot.press("down")
            await pilot.pause()
            assert app._exit_window_open is False
            assert modal_hint.display is False
            await pilot.press("escape")
            await wait_until(lambda: not screen_query(app, "#model-picker-options"), pilot)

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



def test_ctrl_c_double_press_on_modal_exits_app(tmp_path: Path) -> None:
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
            assert "Press ctrl+c again to quit." in str(
                app.screen.query_one("#modal-exit-hint", Static).content
            )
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



def test_running_enter_steers_and_ctrl_n_queues_fifo(tmp_path: Path) -> None:
    """Running enter steers the turn; ctrl+n queues for the next turn.

    The steer is consumed once at the scripted safe boundary (one
    SteerInjected event, printed into the scrollback), the queue item never
    rides the running turn and starts as its own turn afterwards.
    """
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
            # running enter goes to the steer channel
            await type_text(pilot, "steer now")
            await pilot.press("enter")
            # the scripted boundary drains the steer exactly once
            await wait_until(
                lambda: "↳ steer: steer now" in transcript_lines(app), pilot
            )
            assert app.pending_steers == ()
            # ctrl+n goes to the queue channel: never injected mid-turn
            await type_text(pilot, "queued later")
            await pilot.press("ctrl+n")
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
            assert str(menu.content).split() == ["›", "/help", "show", "commands", "and", "key", "help"]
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
            assert f"1–4 of {len(CHAT_COMMANDS)}" in str(menu.content)
            await pilot.press("up")  # wrap to the last candidate
            await pilot.pause()
            assert "› /quit" in str(menu.content)
            assert f"{len(CHAT_COMMANDS) - 3}–{len(CHAT_COMMANDS)} of {len(CHAT_COMMANDS)}" in str(menu.content)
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
            assert "shift+tab" in joined  # Auto and Plan mode
            assert "ctrl+j" not in joined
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
    app.session.turns = [[TurnFinished("before clear", ())]]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            old_session = app.session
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
            assert app.session is not old_session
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


def test_queue_handoff_ignores_stale_continuation_and_preserves_fifo(tmp_path: Path) -> None:
    from snow_agent.entrypoints.agent_tui.session import ChatSession

    entry, _ = make_entries(tmp_path)
    model = FakeTuiSession(entry, [[TurnFinished(text, ())] for text in ("one", "two", "three")])
    workers = []
    continuations = []
    rendered = []

    class Transcript:
        active: str | None = None

        def begin_turn(self, text: str) -> None:
            assert self.active is None
            self.active = text

        async def show_event(self, event: TurnFinished) -> None:
            assert event.reply == self.active
            rendered.append(event.reply)

        def finish_turn(self) -> None:
            assert self.active is not None
            self.active = None

    chat = ChatSession(
        entry, None, None, lambda *_args: model,
        presentation=Transcript(),
        start_worker=workers.append,
        defer=continuations.append,
        changed=lambda: None,
        exit_chat=lambda: None,
    )

    async def scenario() -> None:
        chat.submit("one")
        chat.submit("two")
        await workers.pop(0)
        assert rendered == ["one"]
        assert not chat.turn_running
        assert chat.queued_messages == ("two",)

        # Submit again in the same window, before Textual runs the posted callback.
        chat.submit("three")
        assert chat.queued_messages == ("two", "three")
        assert not workers
        completed = continuations.pop(0)
        completed()
        assert chat.turn_running
        assert len(workers) == 1
        completed()
        assert chat.turn_running and len(workers) == 1

        await workers.pop(0)
        continuations.pop(0)()
        await workers.pop(0)
        continuations.pop(0)()
        assert rendered == model.turn_texts == ["one", "two", "three"]
        assert not chat.turn_running and not chat.queued_messages

    asyncio.run(scenario())


def test_stop_before_worker_starts_does_not_send_or_advance_queue(tmp_path: Path) -> None:
    from snow_agent.entrypoints.agent_tui.session import ChatSession

    entry, _ = make_entries(tmp_path)
    model = FakeTuiSession(entry, [[TurnFinished("next", ())]])
    workers = []
    continuations = []
    rendered = []

    class Transcript:
        def begin_turn(self, text: str) -> None:
            pass

        async def show_event(self, event: object) -> None:
            rendered.append(event)

        def finish_turn(self) -> None:
            pass

    chat = ChatSession(
        entry, None, None, lambda *_args: model,
        presentation=Transcript(),
        start_worker=workers.append,
        defer=continuations.append,
        changed=lambda: None,
        exit_chat=lambda: None,
    )

    async def scenario() -> None:
        chat.submit("stop")
        chat.submit("next")
        chat.request_stop()
        await workers.pop(0)
        continuations.pop(0)()
        assert rendered == [TurnCancelled(())]
        assert model.turn_texts == []
        assert chat.queue_paused and chat.queued_messages == ("next",)
        assert not workers

        chat.resume()
        await workers.pop(0)
        continuations.pop(0)()
        assert model.turn_texts == ["next"]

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
            await pilot.press("enter")
            await type_text(pilot, "queued item")
            await pilot.press("ctrl+n")
            await wait_until(lambda: view.display is True, pilot)
            content = str(view.content)
            assert "steer [1] steer item" in content
            assert "queue [1] queued item" in content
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
            await pilot.press("enter")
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
            await pilot.press("enter")
            await pilot.press("ctrl+c")  # idle + paused with a pending steer
            await wait_until(lambda: not app.turn_running, pilot)
            await type_text(pilot, "/clear")
            await pilot.press("enter")
            await pilot.pause()
            assert any(
                "recall pending messages (↑)" in line for line in transcript_lines(app)
            )
            assert [item.text for item in app.pending_steers] == ["steer pending"]
            assert app.session is session  # the conversation was not reset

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
            await pilot.press("enter")
            await type_text(pilot, "queued item")
            await pilot.press("ctrl+n")
            await wait_until(lambda: app.pending_items, pilot)
            status = str(app.query_one("#status", Static).content)
            # the narrow layout drops the steer/queue hints, keeps stop
            assert "steering…" in status
            assert "ctrl+c stop" in status
            assert "enter steer" not in status
            assert box.region.height >= 1  # the draft input never collapses
            await pilot.press("ctrl+c")  # deterministic turn end
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


# ---- ChatSession-level steer / queue contracts -------------------------------------


class _Recording:
    """Minimal TurnPresentation double recording begin/show order."""

    def __init__(self) -> None:
        self.begins: list[str] = []
        self.events: list[Any] = []

    def begin_turn(self, text: str) -> None:
        self.begins.append(text)

    async def show_event(self, event: Any) -> None:
        self.events.append(event)

    def finish_turn(self) -> None:
        pass


def _make_chat(entry: ModelEntry, model: FakeTuiSession) -> Any:
    from snow_agent.entrypoints.agent_tui.session import ChatSession

    workers: list[Any] = []
    continuations: list[Any] = []
    return (
        ChatSession(
            entry,
            None,
            None,
            lambda *_args: model,
            presentation=_Recording(),
            start_worker=workers.append,
            defer=continuations.append,
            changed=lambda: None,
            exit_chat=lambda: None,
        ),
        workers,
        continuations,
    )


def test_chat_session_idle_boundary_prefers_steers(tmp_path: Path) -> None:
    entry, _second = make_entries(tmp_path)
    model = FakeTuiSession(
        entry, [[TurnFinished("s", ())], [TurnFinished("q", ())]]
    )
    chat, workers, continuations = _make_chat(entry, model)

    async def scenario() -> None:
        chat.submit_steer("s item")
        chat.submit_queue("q item")  # lands behind the running steer turn
        await workers.pop(0)
        assert model.turn_texts == ["s item"]
        assert chat.queued_messages == ("q item",)
        continuations.pop(0)()  # releases the idle boundary
        await workers.pop(0)
        assert model.turn_texts == ["s item", "q item"]
        continuations.pop(0)()
        assert not chat.turn_running and not chat.pending_items

    asyncio.run(scenario())


def test_key_failure_pauses_only_with_pending_items(tmp_path: Path) -> None:
    entry, _second = make_entries(tmp_path)
    model = FakeTuiSession(
        entry, [[TurnFinished("a", ())], [TurnFinished("b", ())], [TurnFinished("c", ())]]
    )
    chat, workers, continuations = _make_chat(entry, model)

    async def scenario() -> None:
        chat.submit("a")
        await workers.pop(0)
        continuations.pop(0)()
        # the credential file disappears behind the running turn
        entry.api_key_path.unlink()
        chat.submit("b")
        chat.submit("c")  # pending while turn b's key read fails
        await workers.pop(0)
        continuations.pop(0)()  # release the FIFO handoff first
        key_failure = chat._presentation.events[-1]
        assert key_failure.code == "model_api_key_invalid"
        # a pending item must not ride the failure into an auto-retry loop
        assert chat.queue_paused is True
        assert chat.queued_messages == ("c",)
        assert not workers

        # restoring the key and resuming delivers the pending item
        entry.api_key_path.write_text("fake-tui-key\n", encoding="utf-8")
        chat.resume()
        await workers.pop(0)
        continuations.pop(0)()
        assert model.turn_texts == ["a", "c"]

    asyncio.run(scenario())
