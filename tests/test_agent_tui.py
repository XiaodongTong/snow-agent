"""Headless TUI tests for the built-in agent.

The textual App is driven through ``app.run_test()`` with real key presses
whenever the behaviour lives in key routing: enter sends, shift+enter inserts
a newline, ctrl+c stops/clears and double ctrl+c quits, the command menu
consumes navigation keys. The fake session factory is injected into the
constructor, so no model adapter and no network are involved; fake sessions
yield real ``agent_loop`` event dataclasses. The project tests run on plain
pytest without an asyncio plugin, so every test drives its async body with
``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from textual import events
from textual.widgets import Input, Markdown, OptionList, Static, TextArea

from snow_agent.core.agent_loop import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints import tui


class WaitCancel:
    """Script step that blocks the fake turn until session.cancel()."""


class WaitBrief:
    """Script step that keeps the fake turn busy for a moment.

    Long enough for the pilot to type and queue follow-up drafts while the
    turn is still running.
    """


class FakeTuiSession:
    """Scripted AgentSession stand-in; each entry of ``turns`` is one turn."""

    def __init__(self, entry: ModelEntry, turns: list[list[Any]]) -> None:
        self.entry = entry
        self.thinking: Any = None
        self.turns = [list(turn) for turn in turns]
        self.turn_texts: list[str] = []
        self.cancel_requested = False
        self._cancel_event = asyncio.Event()
        self.running = False

    def switch_model(self, entry: ModelEntry, *, thinking: Any = None) -> None:
        self.entry = entry
        self.thinking = thinking

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.running = True
        try:
            self.turn_texts.append(user_text)
            script = self.turns.pop(0)
            for step in script:
                if isinstance(step, WaitCancel):
                    await self._cancel_event.wait()
                    continue
                if isinstance(step, WaitBrief):
                    await asyncio.sleep(2.0)
                    continue
                yield step
        finally:
            self.running = False

    def cancel(self) -> None:
        self.cancel_requested = True
        self._cancel_event.set()


def make_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """Two model entries sharing one fake key file."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    first = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    second = ModelEntry(
        id="MiniMax-M3.1-flash",
        provider="minimax",
        protocol="anthropic",
        base_url="https://api.minimaxi.com/anthropic",
        model="MiniMax-M3.1-flash",
        api_key_path=key,
    )
    return first, second


def make_app(
    tmp_path: Path,
    sessions: dict[str, FakeTuiSession],
    first: ModelEntry,
    second: ModelEntry,
) -> Any:
    """The real TUI App with the fake session factory injected."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace, sensitive_paths=[first.api_key_path]),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )


async def wait_until(predicate: Any, pilot: Any, timeout: float = 5.0) -> None:
    """Spin the app loop until ``predicate`` holds or the timeout hits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await pilot.pause()
    raise AssertionError("condition not met before timeout")


def static_texts(app: Any, selector: str) -> list[str]:
    return [str(widget.content) for widget in app.query(selector)]


async def type_text(pilot: Any, text: str) -> None:
    """Type through the real key path, one character at a time."""
    for char in text:
        await pilot.press(char)


def screen_query(app: Any, selector: str) -> Any:
    """Query the active screen only: modal pickers live outside App.query."""
    return app.screen.query(selector)


# ---- launch guards ------------------------------------------------------------------


def test_launch_non_tty_returns_1_with_error(capsys) -> None:
    code = tui.launch([])
    captured = capsys.readouterr()
    assert code == 1
    assert "agent_chat_not_interactive" in captured.err
    assert "agent run" in captured.err


# ---- app lifecycle ------------------------------------------------------------------


def test_app_builds_with_fake_factory_and_header(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, [])}
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            header = str(app.query_one("#header", Static).content)
            assert "gpt-6-luna" in header
            assert "openai" in header
            # workspace bar continuously shows the resolved absolute tool workspace
            ws_bar = str(app.query_one("#workspace-bar", Static).content)
            assert str(app._tools.root) in ws_bar
            assert app.workspace_path == app._tools.root
            assert app.turn_running is False
            assert app.session is sessions[first.id]
            # compact status line with shift+enter hint, no ctrl+j
            status = str(app.query_one("#status", Static).content)
            assert "ready" in status and "enter" in status and "shift+enter" in status
            assert "ctrl+j" not in status
            # footer shows shift+enter Newline, never ctrl+j or esc Stop
            footer_text = app.screen._compositor.render_strips()[-1].text
            assert "Newline" in footer_text
            assert "^j" not in footer_text and "ctrl+j" not in footer_text
            assert "Stop" not in footer_text or "^c" in footer_text
            assert "esc Stop" not in footer_text
            # the chat input holds focus, not any top control
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


async def press_enter_and_finish(app: Any, pilot: Any) -> None:
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


# ---- send, newline and continuation -----------------------------------------------


def test_enter_sends_once_shift_enter_inserts_newline_and_ctrl_j_disabled(
    tmp_path: Path,
) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TurnFinished("Hello", ("out.md",))],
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
            assert any("Hello" in m.source for m in app.query(Markdown))
            assert any("hello task" in text for text in static_texts(app, ".user-msg"))
            assert any("files: out.md" in text for text in static_texts(app, ".note"))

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
            # turn without created files must NOT append "no files created"
            assert not any(
                "no files created" in text for text in static_texts(app, ".note")
            )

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
            assert app._menu_open is False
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
            # heights include the TextArea's own two border rows, so the
            # compact start still shows one visible content line
            assert box.styles.height.value == 3  # compact start
            await type_text(pilot, "hello")
            await pilot.pause()
            strips = app.screen._compositor.render_strips()
            assert any("hello" in strip.text for strip in strips), (
                "the typed draft must be visible in the rendered screen"
            )
            box.text = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl"
            await pilot.pause()
            assert box.styles.height.value == 10  # capped growth: 8 lines + borders

    asyncio.run(scenario())


# ---- readline editing -----------------------------------------------------------------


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


# ---- stop, exit and ctrl+c layering ------------------------------------------------------


def test_escape_does_not_stop_running_turn_and_ctrl_c_stops(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(created_files=())],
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
            assert "再按一次 Ctrl+C 退出" in str(app.query_one("#status", Static).content)
            assert any("turn cancelled." in text for text in static_texts(app, ".note"))
            assert not any("no files created" in text for text in static_texts(app, ".note"))

            # Another key cancels the exit window; the next turn keeps the same session
            assert app.session is session
            box.text = "follow-up"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app._exit_window_open is False
            assert session.turn_texts == ["first", "follow-up"]
            assert any("second answer" in m.source for m in app.query(Markdown))

    asyncio.run(scenario())


def test_ctrl_c_double_press_exits_idle_draft_running_and_modals(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(created_files=())],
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
            assert app._history[-1] == "precious draft"
            assert app._exit_window_open is True
            assert "再按一次 Ctrl+C 退出" in str(app.query_one("#status", Static).content)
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
            assert "再按一次 Ctrl+C 退出" in str(app.query_one("#status", Static).content)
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
            assert "再按一次 Ctrl+C 退出" in str(modal_hint.content)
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
            [WaitCancel(), TurnCancelled(created_files=())],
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
            assert "再按一次 Ctrl+C 退出" in str(app.query_one("#status", Static).content)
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
            assert "再按一次 Ctrl+C 退出" in str(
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
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(created_files=())]])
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


# ---- queue while running -------------------------------------------------------------------


def test_running_enter_queues_fifo_and_executes_once(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [WaitBrief(), TurnFinished("one", ())],
            [WaitBrief(), TurnFinished("two", ())],
            [TurnFinished("three", ())],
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
            # queue two follow-ups while the first turn runs
            await type_text(pilot, "task two")
            await pilot.press("enter")
            await pilot.pause()
            await type_text(pilot, "task three")
            await pilot.press("enter")
            await pilot.pause()
            # task two is queued (or already popped into the running turn);
            # task three must still be waiting
            assert "task three" in app.queued_messages
            assert app.turn_running
            # each queued message runs exactly once, in FIFO order
            await wait_until(
                lambda: session.turn_texts == ["task one", "task two", "task three"],
                pilot,
            )
            assert not app.turn_running
            assert app.queued_messages == ()

    asyncio.run(scenario())


def test_up_recalls_queued_message_and_cancel_pauses_queue(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [WaitCancel(), TurnCancelled(created_files=())],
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
    session = FakeTuiSession(
        first,
        [
            [WaitBrief(), TurnFailed("model_auth_failed", "rejected", ("Check the key.",), ())],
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
            await pilot.pause()
            await wait_until(lambda: not app.turn_running, pilot)
            # the failure paused the queue instead of running the follow-up
            assert app.queue_paused is True
            assert app.queued_messages == ("after failure",)
            errors = static_texts(app, ".error")
            assert any("error[model_auth_failed]" in text for text in errors)
            # submitting a draft (or empty enter) resumes explicitly, in order
            box.text = ""
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(
                lambda: session.turn_texts == ["will fail", "after failure"], pilot
            )
            assert app.queue_paused is False

    asyncio.run(scenario())


# ---- history and search -----------------------------------------------------------------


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
            box.text = "draft to keep"
            await pilot.pause()
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert screen_query(app, "#history-search")
            query = app.screen.query_one("#history-query", Input)
            assert query.has_focus
            query.value = "needle"
            await pilot.pause()
            options = app.screen.query_one("#history-options", OptionList)
            assert options.option_count == 1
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


# ---- slash commands ----------------------------------------------------------------------


def make_grouped_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """One flat entry plus one provider entry carrying reasoning options."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    flat = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    zhipu = ModelEntry(
        id="zhipu/glm-4.7",
        provider="zhipu",
        protocol="openai",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-4.7",
        api_key_path=key,
        provider_name="Zhipu GLM",
        reasoning=True,
        reasoning_options=({"type": "effort", "values": ["low", "high"]},),
    )
    return flat, zhipu


def make_grouped_app(
    tmp_path: Path, sessions: dict[str, FakeTuiSession], first: ModelEntry, second: ModelEntry
) -> Any:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )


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
            menu = app.query_one("#command-menu")
            assert menu.display is True
            prompts = [str(child.content) for child in menu.children]
            assert any(prompt.startswith("/help") for prompt in prompts)
            assert any(prompt.startswith("/model [ID]") for prompt in prompts)
            await type_text(pilot, "he")
            await pilot.pause()
            prompts = [str(child.content) for child in menu.children]
            assert prompts == ["/help         show commands and key help"]
            # tab completes the highlighted candidate
            await pilot.press("tab")
            await pilot.pause()
            assert box.text == "/help"
            # esc closes the menu and keeps the text
            await pilot.press("escape")
            await pilot.pause()
            assert menu.display is False
            assert box.text == "/help"
            # enter on the complete command executes it
            await pilot.press("enter")
            await pilot.pause()
            assert any("/model" in text for text in static_texts(app, ".note"))
            assert box.text == ""
            assert not any(
                isinstance(m, Markdown) and m.source for m in app.query(Markdown)
            ) or not any(m.source.strip() for m in app.query(Markdown))

    asyncio.run(scenario())


def test_menu_enter_executes_with_argument(tmp_path: Path) -> None:
    """Typing '/model zhipu/glm-4.7' with the menu open switches directly."""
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
            await type_text(pilot, "/model zhipu/glm-4.7")
            await pilot.pause()
            assert app._menu_open  # the menu is visible during typing
            await pilot.press("enter")
            for _ in range(50):
                await pilot.pause()
                if screen_query(app, "#thinking-picker-options"):
                    break
            # the argument is honoured: the thinking page for that model opens
            assert screen_query(app, "#thinking-picker-options")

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
            errors = static_texts(app, ".error")
            assert any("unknown command" in text for text in errors)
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
            assert app._menu_open is False  # multi-line is never a command menu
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
            notes = static_texts(app, ".note")
            joined = "\n".join(notes)
            for cmd in tui.CHAT_COMMANDS:
                assert cmd["usage"] in joined
            assert "shift+enter" in joined
            assert "ctrl+j" not in joined
            assert "stop the running turn" not in joined.lower().split("esc", 1)[1].splitlines()[0]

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


def test_clear_resets_conversation_and_model_context(tmp_path: Path) -> None:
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
    app._session.turns = [[TurnFinished("before clear", ())]]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            old_session = app.session
            await type_text(pilot, "hello")
            await press_enter_and_finish(app, pilot)
            # one turn block holding the user message, answer and note
            assert len(app._conversation.children) == 1
            assert len(app._conversation.children[0].children) > 1
            await type_text(pilot, "/clear")
            await pilot.press("enter")
            await pilot.pause()
            conv = app.query_one("#conversation")
            assert len(conv.children) == 1  # only the cleared note remains
            assert app.session is not old_session
            assert old_session.turn_texts == ["hello"]
            notes = static_texts(app, ".note")
            assert any("cleared" in text for text in notes)
            # the next turn hits the fresh session (empty protocol history)
            await type_text(pilot, "next")
            await press_enter_and_finish(app, pilot)
            assert pool.created[-1].turn_texts == ["next"]

    asyncio.run(scenario())


def test_clear_and_model_refused_while_running(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(created_files=())]])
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
            notes = static_texts(app, ".note")
            assert any("Stop the turn (ctrl+c)" in text for text in notes)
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


# ---- model and thinking selection ----------------------------------------------------------


async def focus_and_enter(pilot: Any, option_list: Any) -> None:
    """Wait until the option list holds focus, then press enter."""
    await wait_until(lambda: option_list.has_focus, pilot)
    await pilot.press("enter")


async def pick_highlighted(pilot: Any, option_list: Any) -> None:
    """Confirm the highlighted option directly via enter.

    Picker screens keep focus in the search input while up/down move the
    highlight; enter confirms whatever is highlighted without changing focus.
    """
    del option_list
    await pilot.press("enter")


async def open_model_picker(pilot: Any, app: Any) -> Any:
    app.query_one("#input", TextArea).text = "/model"
    await pilot.press("enter")
    await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
    return app.screen.query_one("#model-picker-options", OptionList)


def test_model_picker_search_and_current_marking(tmp_path: Path) -> None:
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
            picker = await open_model_picker(pilot, app)
            search = app.screen.query_one("#picker-search", Input)
            assert search.has_focus  # typing filters immediately
            prompts = [str(option.prompt) for option in picker.options]
            assert "── Zhipu GLM ──" in prompts
            assert "── openai ──" in prompts
            assert any("● gpt-6-luna" in prompt for prompt in prompts)
            highlighted = picker.get_option_at_index(picker.highlighted)
            assert highlighted.id == first.id  # the current model is preselected

            # up/down from search box moves highlight across groups, skipping disabled headers
            await pilot.press("down")
            await pilot.pause()
            assert search.has_focus  # focus stays in the search input
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            await pilot.press("up")
            await pilot.pause()
            assert search.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == first.id

            # continuing to type filters immediately while focus is still in search
            await type_text(pilot, "zhipu")
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "1" in status
            assert picker.get_option_at_index(picker.highlighted).id == second.id

            # empty search result: enter must not select or dismiss
            search.value = "nothing-matches"
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "no model matches" in status
            assert picker.highlighted is None
            await pilot.press("enter")
            await pilot.pause()
            assert screen_query(app, "#model-picker-options")
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


def test_model_picker_keyboard_nav_and_thinking_direct_select_keeps_history(
    tmp_path: Path,
) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(first, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            search = app.screen.query_one("#picker-search", Input)
            assert search.has_focus
            # down skips the disabled "── Zhipu GLM ──" header onto zhipu/glm-4.7
            await pilot.press("down")
            await pilot.pause()
            assert search.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            # enter directly from search box opens thinking picker for zhipu/glm-4.7
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            await wait_until(lambda: thinking.has_focus, pilot)
            # keyboard down twice (default -> low -> high) then enter
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            assert app.session is shared  # existing session history preserved

    asyncio.run(scenario())


def test_thinking_cancel_returns_to_picker_and_applies_nothing(tmp_path: Path) -> None:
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
            picker = await open_model_picker(pilot, app)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == second.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 0  # provider default for a new model
            await pilot.press("escape")  # cancel the thinking stage
            await wait_until(
                lambda: bool(screen_query(app, "#model-picker-options")), pilot
            )
            assert app.current_entry.id == first.id  # nothing applied
            await pilot.press("escape")  # cancel the whole flow
            await wait_until(lambda: not screen_query(app, "#model-picker-options"), pilot)
            assert app.current_entry.id == first.id
            assert app.current_thinking is None
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


def test_model_picker_confirms_thinking_and_switch(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(first, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == second.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            prompts = [str(option.prompt) for option in thinking.options]
            assert prompts[0] == "provider default"
            assert "thinking: high" in prompts
            thinking.highlighted = prompts.index("thinking: high")
            await focus_and_enter(pilot, thinking)
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            header = str(app.query_one("#header", Static).content)
            assert "zhipu/glm-4.7" in header and "thinking: high" in header
            assert app.session is shared  # protocol-neutral history kept
            notes = static_texts(app, ".note")
            assert any(
                "Switched to zhipu/glm-4.7 (thinking: high)." in text for text in notes
            )
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


def test_same_model_preselects_current_thinking(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(second, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, second, first)
    app._thinking = _effort_choices(second)[-1]  # thinking: high

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            # /model ID on the same model: preselect the current intensity
            app.query_one("#input", TextArea).text = "/model zhipu/glm-4.7"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 2  # index 2 = thinking: high
            await pilot.press("escape")
            await pilot.pause()
            assert app.current_entry.id == second.id
            assert app.current_thinking is app._thinking  # unchanged

    asyncio.run(scenario())


def _effort_choices(entry: ModelEntry) -> tuple[Any, ...]:
    from snow_agent.core.agent_models import thinking_choices

    return tuple(thinking_choices(entry))


def test_flat_model_switches_without_thinking_page(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    app = make_grouped_app(tmp_path, sessions, second, first)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == first.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(lambda: app.current_entry.id == first.id, pilot)
            assert app.current_thinking is None
            assert not screen_query(app, "#thinking-picker-options")

    asyncio.run(scenario())


def test_model_id_unknown_reports_error(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path, {first.id: FakeTuiSession(first, [])}, first, second
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/model does-not-exist"
            await pilot.press("enter")
            await wait_until(
                lambda: any(
                    "does-not-exist" in text for text in static_texts(app, ".error")
                ),
                pilot,
            )
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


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


# ---- reading, focus and status --------------------------------------------------------------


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
                app._post_line(f"line {index}", "note")
            await pilot.pause()
            await pilot.pause()
            assert app._follow is True
            assert conv.scroll_offset.y == conv.max_scroll_y
            await pilot.press("pageup")
            await pilot.pause()
            await pilot.pause()
            assert conv.scroll_offset.y < conv.max_scroll_y
            assert app._follow is False
            # new output while reading: no scroll steal, unread hint shows
            app._post_line("new event", "note")
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            assert conv.scroll_offset.y < conv.max_scroll_y
            assert app._unread >= 1
            assert "↓" in str(app.query_one("#status", Static).content)
            await pilot.press("ctrl+end")
            await pilot.pause()
            await pilot.pause()
            assert app._follow is True
            assert app._unread == 0
            assert box.text == ""  # the draft was never touched

    asyncio.run(scenario())


def test_narrow_terminal_keeps_core_layout_usable(tmp_path: Path) -> None:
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
        tools=WorkspaceTools(long_ws, sensitive_paths=[first.api_key_path]),
        workspace=long_ws,
        session_factory=lambda entry, tools, thinking=None: FakeTuiSession(first, []),
    )

    async def scenario() -> None:
        async with app.run_test(size=(60, 18)) as pilot:
            await pilot.pause()
            conv = app.query_one("#conversation")
            box = app.query_one("#input", TextArea)
            status = app.query_one("#status", Static)
            header = app.query_one("#header", Static)
            ws_bar = app.query_one("#workspace-bar", Static)
            footer = app.query_one("Footer")
            # every core region is present, visible and the input is focused
            assert conv.region.height > 0
            assert box.region.height >= 2
            assert status.region.height >= 1
            assert header.region.height >= 1
            assert ws_bar.region.height >= 1
            assert footer.region.height >= 1
            assert box.has_focus
            # long absolute workspace path wraps and remains readable across strips
            resolved_str = str(long_ws.resolve())
            assert resolved_str in str(ws_bar.content)
            rendered = "".join(
                strip.text.strip() for strip in app.screen._compositor.render_strips()[:6]
            )
            assert resolved_str in rendered
            assert "subproject-gamma" in rendered
            # a long model id must not push the input off screen
            long_entry = second if len(second.id) > len(first.id) else first
            app._switch_entry(long_entry, None)
            await pilot.pause()
            assert app.query_one("#input", TextArea).region.height >= 2

    asyncio.run(scenario())


# ---- provider setup wizard ------------------------------------------------------------


def _mini_catalog() -> Any:
    from snow_agent.core.provider_catalog import ProviderCatalog

    return ProviderCatalog(
        {
            "minimax-cn": {
                "name": "MiniMax China",
                "api": "https://api.minimaxi.com/anthropic",
                "env": ["MINIMAX_API_KEY"],
                "models": {
                    "MiniMax-M2.5": {"name": "MiniMax M2.5", "reasoning": False},
                },
            },
            "zhipu": {
                "name": "Zhipu GLM",
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": ["ZHIPUAI_API_KEY"],
                "models": {
                    "glm-4.7": {
                        "name": "GLM-4.7",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    }
                },
            },
        }
    )


def _discovered() -> Any:
    from snow_agent.core.provider_models import DiscoveredModel

    return [
        DiscoveredModel(
            id="glm-4.6", name=None, reasoning=False, reasoning_options=(), source="endpoint"
        ),
        DiscoveredModel(
            id="glm-4.7",
            name="GLM-4.7",
            reasoning=True,
            reasoning_options=({"type": "effort", "values": ["low", "high"]},),
            source="endpoint",
        ),
    ]


async def wait_for_stage(app: Any, pilot: Any, selector: str) -> None:
    await wait_until(lambda: bool(app.query(selector)), pilot)
    await pilot.pause()


def test_setup_wizard_saves_provider_and_models(tmp_path: Path) -> None:
    from snow_agent.core.agent_models import load_models_config, read_api_key

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            # Root provider page has no previous step: Esc Back is hidden from Footer
            assert app.check_action("wizard_back", ()) is False
            footer_text = app.screen._compositor.render_strips()[-1].text
            assert "Back" not in footer_text

            filter_input = app.query_one("#provider-filter", Input)
            assert filter_input.has_focus  # typing filters immediately
            # typing narrows the list and highlights the match
            filter_input.value = "zhip"
            await pilot.pause()
            picker = app.query_one("#provider-list", OptionList)
            assert picker.get_option_at_index(picker.highlighted).id == "zhipu"
            await pilot.press("enter")

            # Step 1/2: single Base URL input with catalog default + Esc Back visible
            await wait_for_stage(app, pilot, "#base-url")
            assert app.check_action("wizard_back", ()) is True
            assert not app.query("#api-key")
            base_url = app.query_one("#base-url", Input)
            assert base_url.has_focus
            assert base_url.value == "https://open.bigmodel.cn/api/paas/v4"
            await pilot.press("enter")  # accepts catalog default -> Step 2/2 API key

            # Step 2/2: single masked API key input, enter fetches immediately
            await wait_for_stage(app, pilot, "#api-key")
            assert not app.query("#base-url")
            api_key = app.query_one("#api-key", Input)
            assert api_key.has_focus
            assert api_key.password is True
            api_key.value = "wizard-key-1"
            await pilot.press("enter")

            # Model stage: enter directly saves and exits without a Save button
            await wait_for_stage(app, pilot, "#model-list")
            assert not app.query("#save-provider")
            models = app.query_one("#model-list", OptionList)
            assert [str(option.prompt) for option in models.options] == [
                "glm-4.6",
                "glm-4.7  · thinking",
            ]
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")  # single enter saves and exits immediately
            await wait_until(lambda: app.result is not None, pilot)

    asyncio.run(scenario())
    assert app.result == config_path
    config = load_models_config(config_path)
    assert [entry.id for entry in config.entries] == ["zhipu/glm-4.6", "zhipu/glm-4.7"]
    assert config.default_id == "zhipu/glm-4.7"
    assert read_api_key(config.entries[0]) == "wizard-key-1"
    assert config.entries[1].reasoning is True
    assert config.entries[1].reasoning_options == (
        {"type": "effort", "values": ["low", "high"]},
    )


def test_setup_wizard_provider_search_arrows_empty_result_and_minimax_catalog_url(
    tmp_path: Path,
) -> None:
    """Focus stays in provider filter while ↑/↓ move highlight; empty result never mis-selects."""
    config_path = tmp_path / "cfg" / "models.yaml"
    captured_urls: list[str] = []

    async def lister(**kwargs: Any) -> list[Any]:
        captured_urls.append(str(kwargs["base_url"]))
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            filter_input = app.query_one("#provider-filter", Input)
            picker = app.query_one("#provider-list", OptionList)
            assert filter_input.has_focus
            # Empty query: Custom endpoint is at index 0, followed by catalog providers
            assert picker.get_option_at_index(0).id == "__custom__"
            assert picker.highlighted == 0

            # ↑/↓ move highlight while focus stays on #provider-filter
            await pilot.press("down")
            await pilot.pause()
            assert filter_input.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == "minimax-cn"
            await pilot.press("down")
            await pilot.pause()
            assert filter_input.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == "zhipu"
            await pilot.press("up")
            await pilot.pause()
            assert filter_input.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == "minimax-cn"

            # Continuing to type filters immediately (still focused in search box)
            await type_text(pilot, "no-such-provider")
            await pilot.pause()
            assert picker.option_count == 0
            assert picker.highlighted is None
            # Empty result: Enter must NOT select Custom endpoint or leave providers stage
            await pilot.press("enter")
            await pilot.pause()
            assert app.query("#provider-list")
            assert not app.query("#base-url")
            assert not app.query("#custom-id")

            # Searching "mini" highlights MiniMax China; Enter opens its catalog default URL
            filter_input.value = "mini"
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == "minimax-cn"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            base_url = app.query_one("#base-url", Input)
            # Catalog URL for MiniMax China is preserved verbatim (never hardcoded)
            assert base_url.value == "https://api.minimaxi.com/anthropic"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "mm-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            # Clicking a model directly saves and exits without any Save button
            models = app.query_one("#model-list", OptionList)
            await pilot.click(models, offset=(2, 1))
            await wait_until(lambda: app.result is not None, pilot)

    asyncio.run(scenario())
    assert captured_urls == ["https://api.minimaxi.com/anthropic"]
    assert app.result == config_path


def test_setup_wizard_esc_back_preserves_form_draft(tmp_path: Path) -> None:
    config_path = tmp_path / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            app.query_one("#base-url", Input).value = "https://custom.zhipu.example/v4"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-2"
            await pilot.press("enter")  # fetch
            await wait_for_stage(app, pilot, "#model-list")
            # esc walks back: models -> api_key (key intact)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#api-key")
            assert app.query_one("#api-key", Input).value == "wizard-key-2"
            # esc again: api_key -> base_url (edited URL intact)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#base-url")
            assert app.query_one("#base-url", Input).value == "https://custom.zhipu.example/v4"
            # esc again: base_url -> providers (query intact, Back hidden)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.query_one("#provider-filter", Input).value == "zhip"
            assert app.check_action("wizard_back", ()) is False
            # esc on the root stage does nothing harmful
            await pilot.press("escape")
            await pilot.pause()
            assert app.query("#provider-filter")
            # forward again: retained URL & key are enough to fetch
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert app.result is None  # never saved


def test_setup_wizard_field_validation_focuses_offender(tmp_path: Path) -> None:
    config_path = tmp_path / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=_unused_lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            # custom endpoint via keyboard: first option is pre-highlighted
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#custom-id")
            custom_id = app.query_one("#custom-id", Input)
            assert custom_id.has_focus
            # enter with an empty id: the error names the field and keeps it
            await pilot.press("enter")
            await pilot.pause()
            assert "invalid_provider_id" in str(
                app.query_one("#cred-status", Static).content
            )
            assert custom_id.has_focus
            await type_text(pilot, "my-vllm")
            await pilot.press("enter")  # custom-id → base-url step
            await wait_for_stage(app, pilot, "#base-url")
            base_url = app.query_one("#base-url", Input)
            assert base_url.has_focus
            # invalid base URL keeps focus and reports invalid_base_url
            base_url.value = "ftp://bad"
            await pilot.press("enter")
            await pilot.pause()
            assert "invalid_base_url" in str(
                app.query_one("#cred-status", Static).content
            )
            assert base_url.has_focus
            base_url.value = "https://my.endpoint/v1"
            await pilot.press("enter")  # base-url → api-key step
            await wait_for_stage(app, pilot, "#api-key")
            assert app.query_one("#api-key", Input).has_focus
            await pilot.press("enter")  # submit with no key
            await pilot.pause()
            status = str(app.query_one("#cred-status", Static).content)
            assert "missing_api_key" in status
            assert app.query_one("#api-key", Input).has_focus

    asyncio.run(scenario())


async def _unused_lister(**kwargs: Any) -> list[Any]:
    return []


def test_setup_wizard_fetch_failure_then_retry(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    config_path = tmp_path / "models.yaml"
    calls: list[int] = []

    async def lister(**kwargs: Any) -> list[Any]:
        calls.append(1)
        if len(calls) == 1:
            raise SnowError(
                "model_auth_failed",
                "The endpoint rejected the credentials while listing models (HTTP 401).",
                next_steps=("Check the API key and base URL, then retry the fetch.",),
            )
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")
            await wait_until(
                lambda: "model_auth_failed"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # retry directly by pressing enter on the key again
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert len(calls) == 2


def test_setup_wizard_slow_fetch_does_not_pull_back_after_leaving(
    tmp_path: Path,
) -> None:
    """A late fetch result must not drag the user to a stage they left."""
    config_path = tmp_path / "models.yaml"
    release = asyncio.Event()
    calls: list[int] = []

    async def lister(**kwargs: Any) -> list[Any]:
        calls.append(1)
        await release.wait()
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")  # URL advances to API key
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")  # slow fetch starts
            await wait_until(
                lambda: "Fetching models"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # walk back to base_url then providers while the request is in flight
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-list")
            release.set()
            for _ in range(10):
                await pilot.pause()
            # the late result landed but must not have advanced the stage
            assert not app.query("#model-list")
            assert app.query("#provider-list")
            # forward again: the retained draft is enough to fetch and pass
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert len(calls) == 2
    assert app.result is None  # never saved in this scenario


def test_setup_wizard_catalog_failure_and_double_ctrl_c_quit(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    def broken_loader() -> Any:
        raise SnowError(
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded.",
            next_steps=("Retry.",),
        )

    app = tui.ProviderSetupApp(
        config_path=tmp_path / "models.yaml",
        catalog_loader=broken_loader,
        model_lister=_unused_lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(
                lambda: "provider_catalog_unavailable"
                in str(app.query_one("#catalog-status", Static).content),
                pilot,
            )
            assert app.query("#retry-catalog")
            assert app.check_action("wizard_back", ()) is False
            # 1st ctrl+c shows exit confirmation and stays alive
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            hint = app.query_one("#setup-exit-status", Static)
            assert hint.display is True
            assert "再按一次 Ctrl+C 退出" in str(hint.content)
            # Another key cancels confirmation
            await pilot.press("tab")
            await pilot.pause()
            assert hint.display is False
            assert app.is_running
            # Two consecutive ctrl+c presses quit without saving
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running
            assert app.result is None

    asyncio.run(scenario())


def test_setup_wizard_double_ctrl_c_works_while_input_focused(tmp_path: Path) -> None:
    app = tui.ProviderSetupApp(
        config_path=tmp_path / "models.yaml",
        catalog_loader=_mini_catalog,
        model_lister=_unused_lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.query_one("#provider-filter", Input).has_focus
            # Even with Input focused, ctrl+c uses the unified exit confirmation
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert "再按一次 Ctrl+C 退出" in str(
                app.query_one("#setup-exit-status", Static).content
            )
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running
            assert app.result is None

    asyncio.run(scenario())


def test_setup_wizard_and_model_picker_tolerate_corrupted_catalog(
    tmp_path: Path,
) -> None:
    """Wizard and /model keep working with missing/corrupted catalog fields."""
    from snow_agent.core.agent_models import load_models_config
    from snow_agent.core.provider_catalog import ProviderCatalog
    from snow_agent.core.provider_models import DiscoveredModel

    corrupted_catalog = ProviderCatalog(
        {
            "broken/id": {"name": "Broken", "api": "https://api.example.com/v1"},
            "bad-url": {"name": "Bad URL", "api": "ftp://nope"},
            "zhipu": {
                "name": ["Not a string"],  # degrades to 'zhipu'
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": 12345,
                "models": {
                    "glm-degraded": {
                        "name": {"bad": 1},
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": 999},  # bad type
                            {"type": "unknown_kind"},
                        ],
                    },
                    "glm-healthy": {
                        "name": "GLM Healthy",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    },
                },
            },
        }
    )

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[DiscoveredModel]:
        catalog_models = kwargs.get("catalog_models") or ()
        return [
            DiscoveredModel(
                id=m.id,
                name=m.name,
                reasoning=m.reasoning,
                reasoning_options=m.reasoning_options,
                source="catalog",
            )
            for m in catalog_models
        ]

    wizard = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=lambda: corrupted_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def run_wizard() -> None:
        async with wizard.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(wizard, pilot, "#provider-list")
            picker = wizard.query_one("#provider-list", OptionList)
            option_ids = [opt.id for opt in picker.options]
            # Broken providers were skipped; zhipu survived with degraded name.
            assert option_ids == ["__custom__", "zhipu"]
            filter_input = wizard.query_one("#provider-filter", Input)
            filter_input.value = "zhip"
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == "zhipu"
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#api-key")
            wizard.query_one("#api-key", Input).value = "wizard-key-corrupt"
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#model-list")
            models_list = wizard.query_one("#model-list", OptionList)
            prompts = [str(opt.prompt) for opt in models_list.options]
            # glm-degraded degraded to no-thinking; glm-healthy kept thinking.
            assert prompts == ["glm-degraded", "glm-healthy  · thinking"]
            models_list.highlighted = 0
            await focus_and_enter(pilot, models_list)
            await wait_until(lambda: wizard.result is not None, pilot)

    asyncio.run(run_wizard())
    config = load_models_config(config_path)
    assert [e.id for e in config.entries] == ["zhipu/glm-degraded", "zhipu/glm-healthy"]
    assert config.entries[0].reasoning is False
    assert config.entries[0].reasoning_options == ()

    # Now drive AgentTuiApp /model on the saved entries: switching to degraded
    # model skips thinking picker and does not crash.
    degraded_entry, healthy_entry = config.entries
    session = FakeTuiSession(healthy_entry, [])
    chat_app = tui.AgentTuiApp(
        entries=config.entries,
        entry=healthy_entry,
        tools=WorkspaceTools(tmp_path),
        workspace=tmp_path,
        session_factory=lambda entry, tools, thinking=None: session,
    )

    async def run_chat() -> None:
        async with chat_app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, chat_app)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == "zhipu/glm-degraded"
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: chat_app.current_entry.id == "zhipu/glm-degraded", pilot
            )
            assert chat_app.current_thinking is None

    asyncio.run(run_chat())


# ---- /connect: in-chat provider wizard -----------------------------------------------------


def _seed_config(tmp_path: Path) -> tuple[Path, Path]:
    """A one-provider models.yaml (api_key_file, no inline key) in the workspace.

    The config file itself therefore starts out unprotected for the file
    tools, so a test can watch ``/connect`` protect it when the first
    inline key arrives.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.key").write_text("seed-key-1\n", encoding="utf-8")
    config_path = ws / "models.yaml"
    config_path.write_text(
        "default_model: openai-cn/gpt-test\n"
        "providers:\n"
        "  - id: openai-cn\n"
        "    name: OpenAI China\n"
        "    protocol: openai\n"
        "    base_url: https://api.example.com/v1\n"
        "    api_key_file: seed.key\n"
        "    models:\n"
        "      - id: gpt-test\n"
        "        name: GPT Test\n",
        encoding="utf-8",
    )
    return config_path, ws


def _make_connect_app(
    tmp_path: Path,
    config_path: Path,
    ws: Path,
    lister: Any,
    sessions: dict[str, FakeTuiSession] | None = None,
    saver: Any = None,
) -> tuple[Any, Any]:
    """The chat app over the seeded config with the wizard collaborators injected."""
    from snow_agent.core.agent_models import load_models_config

    config = load_models_config(config_path)
    store: dict[str, FakeTuiSession] = sessions if sessions is not None else {}

    def factory(entry: Any, tools: Any, thinking: Any = None) -> FakeTuiSession:
        if entry.id not in store:
            store[entry.id] = FakeTuiSession(entry, [])
        return store[entry.id]

    tools = WorkspaceTools(ws, sensitive_paths=[item.api_key_path for item in config.entries])
    app = tui.AgentTuiApp(
        entries=config.entries,
        entry=config.entries[0],
        tools=tools,
        workspace=ws,
        session_factory=factory,
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        provider_saver=saver if saver is not None else tui._default_provider_saver,
    )
    return app, tools


async def open_connect_wizard(pilot: Any, app: Any) -> None:
    """Type /connect through the menu and wait for the wizard's provider page."""
    await type_text(pilot, "/connect")
    await pilot.press("enter")
    await wait_until(
        lambda: bool(screen_query(app, "#provider-list")), pilot
    )


def test_connect_wizard_adds_second_provider_refreshes_picker_and_switch_keeps_context(
    tmp_path: Path,
) -> None:
    """The full /connect loop on a seeded one-provider config.

    Saving merges the second provider into the loaded models.yaml (existing
    provider and default_model preserved), refreshes the grouped /model
    picker (both providers, non-selectable titles), keeps the current model
    and session until an explicit switch, and protects the config file plus
    new key paths for the running session.
    """
    from snow_agent.core.agent_models import load_models_config, read_api_key

    config_path, ws = _seed_config(tmp_path)
    key_marker = "connect-key-9"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app, tools = _make_connect_app(tmp_path, config_path, ws, lister)
    before_bytes = config_path.read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            seeded_session = app.session
            # seeded config carries no inline key: the file tools can read it
            assert tools.execute("Read", {"path": "models.yaml"})["ok"] is True

            # /connect is a menu candidate and opens the wizard as a modal
            await type_text(pilot, "/co")
            menu = app.query_one("#command-menu")
            menu_text = "\n".join(str(child.content) for child in menu.children)
            assert "/connect" in menu_text
            await type_text(pilot, "nnect")
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#provider-list")), pilot)
            assert len(app.screen_stack) == 2
            title = str(screen_query(app, ".stage-title").first().content)
            assert "Add a model provider" in title
            # the config file is protected before any key can be typed or saved
            assert tools.execute("Read", {"path": "models.yaml"})["error"]["code"] == (
                "sensitive_path"
            )

            # provider → base URL (catalog default) → masked key → models
            filter_input = app.screen.query_one("#provider-filter", Input)
            assert filter_input.has_focus
            filter_input.value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: bool(app.screen.query("#base-url")), pilot)
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: bool(app.screen.query("#api-key")), pilot)
            key_input = app.screen.query_one("#api-key", Input)
            assert key_input.password is True
            key_input.value = key_marker
            await pilot.press("enter")
            await wait_until(lambda: bool(app.screen.query("#model-list")), pilot)
            await pilot.press("enter")  # save and return to chat

            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            await wait_until(lambda: "Saved" in "\n".join(static_texts(app, ".note")), pilot)
            notes = "\n".join(static_texts(app, ".note"))
            assert key_marker not in notes  # the key never enters the chat
            assert app.query_one("#input", TextArea).has_focus

            # the picker lists both providers under non-selectable titles and
            # keyboard navigation never rests on a title
            picker = await open_model_picker(pilot, app)
            options = list(picker.options)
            labels = [str(option.prompt) for option in options]
            assert "── OpenAI China ──" in labels
            assert "── Zhipu GLM ──" in labels
            assert any(option.id == "zhipu/glm-4.6" for option in options)
            headers = [option for option in options if option.disabled]
            assert len(headers) == 2
            assert all(header.id is None for header in headers)
            for _ in options:
                await pilot.press("down")
                await pilot.pause()
                assert picker.get_option_at_index(picker.highlighted).disabled is False

            # switch to the added model: thinking picker, context preserved
            search = app.screen.query_one("#picker-search", Input)
            search.value = "glm-4.7"
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            await pilot.press("enter")  # provider default
            await wait_until(lambda: app.current_entry.id == "zhipu/glm-4.7", pilot)
            assert app.session is seeded_session  # same session, history intact
            assert app.current_thinking is None

    asyncio.run(scenario())
    assert config_path.read_bytes() != before_bytes  # the wizard really saved

    merged = load_models_config(config_path)
    assert [entry.id for entry in merged.entries] == [
        "openai-cn/gpt-test",
        "zhipu/glm-4.6",
        "zhipu/glm-4.7",
    ]
    assert merged.default_id == "openai-cn/gpt-test"  # existing default preserved
    assert read_api_key(merged.entries[0]) == "seed-key-1"
    assert read_api_key(merged.entries[1]) == key_marker
    # the running session protects the config file (inline key) and the seed key
    assert tools.execute("Read", {"path": "models.yaml"})["error"]["code"] == "sensitive_path"
    assert tools.execute("Read", {"path": "seed.key"})["error"]["code"] == "sensitive_path"


def test_connect_cancel_and_fetch_error_return_to_chat_without_changes(
    tmp_path: Path,
) -> None:
    """Cancelling (double ctrl+c) or a failing fetch leaves config and session alone."""
    config_path, ws = _seed_config(tmp_path)

    async def lister(**kwargs: Any) -> list[Any]:
        from snow_agent.core.errors import SnowError

        raise SnowError(
            "model_request_failed",
            "The endpoint rejected the request.",
            next_steps=("Check the base URL and key, then retry.",),
        )

    app, tools = _make_connect_app(tmp_path, config_path, ws, lister)
    before_bytes = config_path.read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.session
            await open_connect_wizard(pilot, app)
            filter_input = app.screen.query_one("#provider-filter", Input)
            filter_input.value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: bool(app.screen.query("#base-url")), pilot)
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: bool(app.screen.query("#api-key")), pilot)
            app.screen.query_one("#api-key", Input).value = "doomed-key"
            await pilot.press("enter")

            # the fetch error surfaces in the wizard and never reaches the chat
            status = app.screen.query_one("#cred-status", Static)
            await wait_until(lambda: "model_request_failed" in str(status.content), pilot)
            conversation = "\n".join(
                str(w.content) for w in app.query("#conversation Static")
            )
            assert "model_request_failed" not in conversation
            assert "doomed-key" not in conversation

            # double ctrl+c: first prompts in the wizard, second dismisses it
            await pilot.press("ctrl+c")
            exit_bar = app.screen.query_one("#setup-exit-status", Static)
            assert exit_bar.display is True
            await pilot.press("ctrl+c")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert config_path.read_bytes() == before_bytes
            assert app.session is session
            assert app.query_one("#input", TextArea).has_focus
            notes = "\n".join(static_texts(app, ".note"))
            assert "Saved" not in notes

    asyncio.run(scenario())
    assert config_path.read_bytes() == before_bytes


def test_connect_refused_while_turn_running_keeps_draft(tmp_path: Path) -> None:
    """/connect during a running turn behaves like /model: note, draft kept."""
    config_path, ws = _seed_config(tmp_path)

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app, _tools = _make_connect_app(tmp_path, config_path, ws, lister)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.session
            session.turns = [[WaitBrief(), TurnFinished(reply="busy reply", created_files=())]]
            app._input.text = "hello"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)

            await type_text(pilot, "/connect")
            await pilot.press("enter")
            notes = "\n".join(static_texts(app, ".note"))
            await wait_until(
                lambda: "Finish or cancel the current turn" in notes, pilot
            )
            assert len(app.screen_stack) == 1  # no wizard opened
            assert app._input.text == "/connect"  # draft stays for editing

            await pilot.press("ctrl+c")  # stop the turn before teardown
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


# ---- turn stream: thinking blocks and event ordering --------------------------------------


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


# ---- tool call details: expand / collapse and limits ---------------------------------------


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
    assert tui.TOOL_DETAIL_DISPLAY_BYTES == 4096
    assert tui.TOOL_RESULT_DISPLAY_BYTES == 4096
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


# ---- finished-turn collapse and final-only view ---------------------------------------------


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
            assert len(app._turns) == 3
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
            first_turn = app._turns[0]
            assert first_turn.collapsed is False
            assert all(
                w.display is True for w in first_turn.container.query(".activity")
            )
            assert app._turns[1].collapsed is True

            # ctrl+o again expands everything back, content intact
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert all(turn.collapsed is False for turn in app._turns)
            assert all(w.display is True for w in app.query(".activity"))
            assert all(w.display is True for w in app.query(".assistant-msg"))
            assert all(w.display is False for w in app.query(".turn-summary"))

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
            assert app._turns[0].collapsed is True
            assert app._turns[1].collapsed is False
            for widget in app._turns[1].container.query(".activity"):
                assert widget.display is True
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            # the cancelled turn completed expanded
            assert app._turns[1].collapsed is False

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
            assert "view: full" in str(header.content)

            await pilot.press("ctrl+t")
            await pilot.pause()
            assert "view: final-only" in str(header.content)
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
            fourth = app._turns[3]
            assert fourth.final_reply == "Fourth answer"
            assert fourth.container.query(".assistant-msg")[0].display is True

            # /view toggles back and every block is restored
            box.text = "/view"
            await pilot.press("enter")
            await pilot.pause()
            assert "view: full" in str(header.content)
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
            assert "view: final-only" in str(app.query_one("#header", Static).content)
            box.text = "/view"
            await pilot.press("enter")
            await pilot.pause()
            assert "view: full" in str(app.query_one("#header", Static).content)
            # /help lists the view key and command from the shared tables
            box.text = "/help"
            await pilot.press("enter")
            await pilot.pause()
            joined = "\n".join(static_texts(app, ".note"))
            assert "/view" in joined
            assert "ctrl+t" in joined
            assert "ctrl+o" in joined

    asyncio.run(scenario())


# ---- terminal byte / IME parser unit tests ------------------------------------------------


def test_ime_aware_xterm_parser_sequences() -> None:
    """Verify Kitty associated-text IME commits, release ignore and modifyOtherKeys."""
    parser_cls = tui.ImeAwareXTermParser

    def parse(seq: str) -> list[Any]:
        parser = parser_cls()
        return list(parser.feed(seq)) + list(parser.tick())

    # Kitty Enter carrying Chinese associated text must emit characters, NEVER enter
    chinese_commit = parse("\x1b[13;1;20320:22909u")
    assert [(ev.key, ev.character) for ev in chinese_commit] == [
        ("你", "你"),
        ("好", "好"),
    ]
    assert all(ev.key != "enter" for ev in chinese_commit)

    # Mixed Chinese + ASCII associated text on Enter (no-modifier form)
    mixed_commit = parse("\x1b[13;;20320:97:98u")
    assert [(ev.key, ev.character) for ev in mixed_commit] == [
        ("你", "你"),
        ("a", "a"),
        ("b", "b"),
    ]

    # Standalone Enter sequences still emit enter
    for seq in ("\r", "\x1b[13u", "\x1b[13;1u", "\x1b[13;1;13u", "\x1b[57414u"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["enter"], seq

    # Kitty release event is consumed cleanly without error or submit
    assert parse("\x1b[13;1:3u") == []

    # Shift+Enter across Kitty CSI u, KP Enter and XTerm modifyOtherKeys
    for seq in ("\x1b[13;2u", "\x1b[57414;2u", "\x1b[27;2;13~"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["shift+enter"], seq

    # Alt+Enter across Kitty and XTerm modifyOtherKeys
    for seq in ("\x1b[13;3u", "\x1b[27;3;13~"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["alt+enter"], seq

    # Raw LF and Kitty Ctrl+J parse as ctrl+j, never enter
    for seq in ("\n", "\x1b[106;5u"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["ctrl+j"], seq


def test_filter_ime_burst_events_preserves_standalone_enter_and_strips_same_read_leak() -> None:
    parser_cls = tui.ImeAwareXTermParser

    def feed_chunk(chunk: str) -> list[Any]:
        parser = parser_cls()
        return tui._filter_ime_burst_events(list(parser.feed(chunk)) + list(parser.tick()))

    # Same-read burst: committed text + leaked CR or CSI 13u -> drop trailing enter only
    for burst, expected_text in (
        ("你好\r", "你好"),
        ("你好world\r", "你好world"),
        ("你好\x1b[13u", "你好"),
        ("nihao\r", "nihao"),
    ):
        evts = feed_chunk(burst)
        assert "".join(ev.character for ev in evts) == expected_text
        assert all(ev.key != "enter" for ev in evts)

    # Standalone Enter in the next read submits immediately (no delay / no char-range block)
    assert [ev.key for ev in feed_chunk("\r")] == ["enter"]
    assert [ev.key for ev in feed_chunk("\x1b[13u")] == ["enter"]

    # Bracketed paste stays a single Paste event
    pasted = feed_chunk("\x1b[200~你好\nworld\r\x1b[201~")
    assert len(pasted) == 1 and isinstance(pasted[0], events.Paste)
    assert pasted[0].text == "你好\nworld\r"

    # Shift+Enter following text in one chunk is NOT stripped
    shift_burst = feed_chunk("你好\x1b[13;2u")
    assert [ev.key for ev in shift_burst] == ["你", "好", "shift+enter"]


def test_chat_input_defensively_inserts_printable_enter_event(tmp_path: Path) -> None:
    """Even if a Key('enter', '你') reaches ChatInput directly, it inserts instead of sending."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.post_message(events.Key("enter", "你"))
            box.post_message(events.Key("enter", "好"))
            await pilot.pause()
            assert box.text == "你好"
            assert session.turn_texts == []
            # Subsequent plain Enter sends "你好"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["你好"]

    asyncio.run(scenario())


# ---- streaming markdown click guard --------------------------------------------------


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
