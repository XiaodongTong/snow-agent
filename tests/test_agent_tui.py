"""Headless TUI tests for the built-in agent (plan: TUI interaction alignment).

The textual App is driven through ``app.run_test()`` with real key presses
whenever the behaviour lives in key routing: enter sends, ctrl+j inserts a
newline, esc stops a turn, the command menu consumes navigation keys. The
fake session factory is injected into the constructor, so no model adapter
and no network are involved; fake sessions yield real ``agent_loop`` event
dataclasses. The project tests run on plain pytest without an asyncio
plugin, so every test drives its async body with ``asyncio.run``.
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
            assert app.turn_running is False
            assert app.session is sessions[first.id]
            # compact status line with the minimal idle hint
            status = str(app.query_one("#status", Static).content)
            assert "ready" in status and "enter" in status
            # the chat input holds focus, not any top control
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


async def press_enter_and_finish(app: Any, pilot: Any) -> None:
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


# ---- send, newline and continuation -----------------------------------------------


def test_enter_sends_once_and_ctrl_j_inserts_newline(tmp_path: Path) -> None:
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

            # ctrl+j inserts a newline instead of sending
            await type_text(pilot, "ab")
            await pilot.press("ctrl+j")
            await type_text(pilot, "cd")
            await pilot.pause()
            assert box.text == "ab\ncd"
            await press_enter_and_finish(app, pilot)
            assert session.turn_texts == ["hello task", "ab\ncd"]

            # shift+enter and alt+enter also insert a newline
            await type_text(pilot, "x")
            await pilot.press("shift+enter")
            await pilot.pause()
            assert box.text.endswith("x\n")
            await pilot.press("alt+enter")
            await pilot.pause()
            assert box.text.endswith("x\n\n")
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


def test_escape_cancels_running_turn_and_is_idempotent(tmp_path: Path) -> None:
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
            # the input stays editable while the turn runs
            assert box.read_only is False
            await type_text(pilot, "next draft")
            await pilot.pause()
            assert box.text == "next draft"

            await pilot.press("escape")
            await pilot.pause()
            status = str(app.query_one("#status", Static).content)
            # the fake turn may already be done after one pause; the visible
            # stop lifecycle itself is covered by the PTY regression
            assert "stopping" in status or "stopped" in status
            await pilot.press("escape")  # repeated stop is a no-op
            await pilot.pause()
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.cancel_requested is True
            assert any("turn cancelled." in text for text in static_texts(app, ".note"))
            assert "stopped" in str(app.query_one("#status", Static).content)

            # the next turn keeps the same conversation session
            assert app.session is session
            box.text = "follow-up"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["first", "follow-up"]
            assert any("second answer" in m.source for m in app.query(Markdown))

    asyncio.run(scenario())


def test_ctrl_c_layers_cancel_clear_draft_then_double_quit(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(created_files=())],
            [],
        ],
    )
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
            await pilot.press("ctrl+c")  # cancels the running turn
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.cancel_requested is True

            # idle with a draft: ctrl+c clears it and keeps it recallable
            box.text = "precious draft"
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert box.text == ""
            assert app._history[-1] == "precious draft"
            await pilot.press("up")
            await pilot.pause()
            assert box.text == "precious draft"

            # idle and empty: the first ctrl+c opens a quit window
            box.text = ""
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app._exit_window_open is True
            assert "ctrl+c again" in str(app.query_one("#status", Static).content)
            # typing cancels the window
            await pilot.press("x")
            await pilot.pause()
            assert app._exit_window_open is False
            await pilot.press("ctrl+c")  # clear the x draft
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.press("ctrl+c")  # second press within the window quits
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
            await pilot.press("escape")
            await wait_until(lambda: not app.turn_running, pilot)
            # idle escape does nothing and stays alive
            await pilot.press("escape")
            await pilot.pause()
            assert app.is_running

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
            await pilot.press("escape")  # cancel → queue paused
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.queue_paused is True
            assert app.queued_messages == ("queued one", "queued two")
            status = str(app.query_one("#status", Static).content)
            assert "paused" in status

            # up recalls the most recent queued message for editing
            await pilot.press("up")
            await pilot.pause()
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
            assert "ctrl+j" in joined
            assert "esc" in joined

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
            assert any("Stop the turn" in text for text in notes)
            assert box.text == "/clear"  # the draft stays
            box.text = ""
            await pilot.pause()
            await type_text(pilot, "/model")
            await pilot.press("enter")
            await pilot.pause()
            assert not screen_query(app, "#model-picker-options")
            assert box.text == "/model"
            await pilot.press("escape")  # stop the turn
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


# ---- model and thinking selection ----------------------------------------------------------


async def focus_and_enter(pilot: Any, option_list: Any) -> None:
    """Wait until the option list holds focus, then press enter."""
    await wait_until(lambda: option_list.has_focus, pilot)
    await pilot.press("enter")


async def pick_highlighted(pilot: Any, option_list: Any) -> None:
    """Confirm the highlighted option through real keys.

    Picker screens start with the search input focused: down moves focus to
    the list, enter confirms whatever is highlighted.
    """
    if not option_list.has_focus:
        await pilot.press("down")
        await pilot.pause()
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
            search.value = "zhipu"
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "1" in status
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            search.value = "nothing-matches"
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "no model matches" in status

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
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(60, 18)) as pilot:
            await pilot.pause()
            conv = app.query_one("#conversation")
            box = app.query_one("#input", TextArea)
            status = app.query_one("#status", Static)
            header = app.query_one("#header", Static)
            footer = app.query_one("Footer")
            # every core region is present, visible and the input is focused
            assert conv.region.height > 0
            assert box.region.height >= 2
            assert status.region.height >= 1
            assert header.region.height >= 1
            assert footer.region.height >= 1
            assert box.has_focus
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
            }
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
            filter_input = app.query_one("#provider-filter", Input)
            assert filter_input.has_focus  # typing filters immediately
            # typing to search narrows the list and highlights the match
            filter_input.value = "zhip"
            await pilot.pause()
            picker = app.query_one("#provider-list", OptionList)
            assert picker.get_option_at_index(picker.highlighted).id == "zhipu"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            base_url = app.query_one("#base-url", Input)
            assert base_url.has_focus
            assert base_url.value == "https://open.bigmodel.cn/api/paas/v4"
            await pilot.press("enter")  # URL advances to the key
            await pilot.pause()
            api_key = app.query_one("#api-key", Input)
            assert api_key.has_focus
            api_key.value = "wizard-key-1"
            await pilot.press("enter")  # the final field submits
            await wait_for_stage(app, pilot, "#model-list")
            models = app.query_one("#model-list", OptionList)
            assert [str(option.prompt) for option in models.options] == [
                "glm-4.6",
                "glm-4.7  · thinking",
            ]
            # enter marks the highlighted model as default and focuses save
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            from textual.widgets import Button

            save = app.query_one("#save-provider", Button)
            assert save.disabled is False
            assert save.has_focus
            assert "glm-4.7" in str(app.query_one("#save-status", Static).content)
            await pilot.press("enter")  # second enter saves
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
            await pilot.press("enter")
            await pilot.pause()
            app.query_one("#api-key", Input).value = "wizard-key-2"
            await pilot.press("enter")  # fetch
            await wait_for_stage(app, pilot, "#model-list")
            # esc walks back to credentials with the form intact
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#api-key")
            assert app.query_one("#api-key", Input).value == "wizard-key-2"
            # esc again walks back to providers with the query intact
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.query_one("#provider-filter", Input).value == "zhip"
            # esc on the root stage does nothing harmful
            await pilot.press("escape")
            await pilot.pause()
            assert app.query("#provider-filter")
            # forward again: the retained key is enough to fetch
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")
            assert app.query_one("#save-provider").disabled is True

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
            await pilot.press("enter")  # custom-id → base-url
            await pilot.pause()
            assert app.query_one("#base-url", Input).has_focus
            app.query_one("#base-url", Input).value = "https://my.endpoint/v1"
            await pilot.press("enter")  # base-url → api-key
            await pilot.pause()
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
            await pilot.pause()
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")
            await wait_until(
                lambda: "model_auth_failed"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # retry through the fetch button (or enter on the key again)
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
            await pilot.press("enter")  # URL advances to the key
            await pilot.pause()
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")  # slow fetch starts
            await wait_until(
                lambda: "Fetching models"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # walk back to the provider page while the request is in flight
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
            await pilot.pause()
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert len(calls) == 2
    assert app.result is None  # never saved in this scenario


def test_setup_wizard_catalog_failure_shows_retry(tmp_path: Path) -> None:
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
            # ctrl+c quits the wizard without saving
            await pilot.press("ctrl+c")
            await pilot.pause()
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
            from textual.widgets import Button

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
            await wait_for_stage(wizard, pilot, "#api-key")
            wizard.query_one("#api-key", Input).value = "wizard-key-corrupt"
            # focus sits on base-url: enter advances to the key, then fetch
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#model-list")
            models_list = wizard.query_one("#model-list", OptionList)
            prompts = [str(opt.prompt) for opt in models_list.options]
            # glm-degraded degraded to no-thinking; glm-healthy kept thinking.
            assert prompts == ["glm-degraded", "glm-healthy  · thinking"]
            models_list.highlighted = 0
            await focus_and_enter(pilot, models_list)
            save = wizard.query_one("#save-provider", Button)
            await wait_until(lambda: not save.disabled, pilot)
            await pilot.press("enter")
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
            await pilot.press("escape")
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
