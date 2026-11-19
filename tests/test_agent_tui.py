"""Headless TUI tests for the built-in agent (plan §4).

The textual App is driven through ``app.run_test()`` with a fake session
factory injected into the constructor, so no model adapter and no network are
involved; the fake sessions yield real ``agent_loop`` event dataclasses. The
project tests run on plain pytest without an asyncio plugin, so every test
drives its async body with ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from textual.widgets import Markdown, Select, Static, TextArea

from snow_agent.core.agent_loop import (
    TextDelta,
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


class FakeTuiSession:
    """Scripted AgentSession stand-in; each entry of ``turns`` is one turn."""

    def __init__(self, entry: ModelEntry, turns: list[list[Any]]) -> None:
        self.entry = entry
        self.turns = [list(turn) for turn in turns]
        self.turn_texts: list[str] = []
        self.cancel_requested = False
        self._cancel_event = asyncio.Event()
        self.running = False

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.running = True
        try:
            self.turn_texts.append(user_text)
            script = self.turns.pop(0)
            for step in script:
                if isinstance(step, WaitCancel):
                    await self._cancel_event.wait()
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
        session_factory=lambda entry, tools: sessions[entry.id],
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
        async with app.run_test() as pilot:
            await pilot.pause()
            header = str(app.query_one("#header", Static).content)
            assert "gpt-6-luna" in header
            assert "openai" in header
            assert str(tmp_path / "ws") in header
            select = app.query_one("#model-select", Select)
            assert select.value == "gpt-6-luna"
            assert app.turn_running is False
            assert app.session is sessions[first.id]

    asyncio.run(scenario())


def test_turn_streams_into_markdown_and_files_summary(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TextDelta("Hel"), TextDelta("lo"), TurnFinished("Hello", ("out.md",))]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "hello task"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["hello task"]
            assert any("Hello" in m.source for m in app.query(Markdown))
            assert any("hello task" in text for text in static_texts(app, ".user-msg"))
            assert any("files: out.md" in text for text in static_texts(app, ".note"))
            # The input is immediately usable again.
            assert box.read_only is False
            assert app.query_one("#model-select", Select).disabled is False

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
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("ctrl+j")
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


def test_cancel_re_enables_input_and_session_is_reused(tmp_path: Path) -> None:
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
        async with app.run_test() as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "first"
            await pilot.press("ctrl+j")
            await wait_until(lambda: app.turn_running, pilot)
            assert app.query_one("#model-select", Select).disabled is True

            await pilot.press("ctrl+c")  # cancels the running turn
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.cancel_requested is True
            assert any("turn cancelled." in text for text in static_texts(app, ".note"))
            assert box.read_only is False
            assert app.query_one("#model-select", Select).disabled is False

            # The next turn keeps the same conversation session.
            assert app.session is session
            box.text = "follow-up"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["first", "follow-up"]
            assert any("second answer" in m.source for m in app.query(Markdown))

    asyncio.run(scenario())


def test_model_switch_while_idle_starts_new_conversation(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    sessions = {
        first.id: FakeTuiSession(first, [[TurnFinished("answer one", ())]]),
        second.id: FakeTuiSession(second, []),
    }
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "first turn"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert any("answer one" in m.source for m in app.query(Markdown))

            select = app.query_one("#model-select", Select)
            select.value = second.id  # switch while idle
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.session is sessions[second.id]
            header = str(app.query_one("#header", Static).content)
            assert "MiniMax-M3.1-flash" in header and "minimax" in header
            # The old conversation is gone: no stale assistant answer remains.
            assert not any("answer one" in m.source for m in app.query(Markdown))
            assert any(
                "new conversation started" in text for text in static_texts(app, ".note")
            )
            # The old session received no further turns.
            assert sessions[first.id].turn_texts == ["first turn"]

    asyncio.run(scenario())


def test_model_switch_while_running_is_refused(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(created_files=())]])
    sessions = {first.id: session, second.id: FakeTuiSession(second, [])}
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "long task"
            await pilot.press("ctrl+j")
            await wait_until(lambda: app.turn_running, pilot)
            select = app.query_one("#model-select", Select)
            assert select.disabled is True  # the menu is disabled while running
            select.value = second.id  # even a forced change is refused
            await pilot.pause()
            assert app.current_entry.id == first.id
            assert app.session is session
            assert any(
                "before switching models" in text for text in static_texts(app, ".note")
            )
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.current_entry.id == first.id

    asyncio.run(scenario())
