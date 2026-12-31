"""Built-in agent session persistence through the chat TUI.

Component tests drive the real inline App with pilot and a scripted
AgentSession double that carries ``conversation_history``, over the real
session store, locks and controllers. A PTY e2e section (``e2e`` marker)
then drives two real ``agent chat`` processes over a fake OpenAI endpoint:
resume with replay across processes and the cross-process ``session_in_use``
refusal.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input, Static, TextArea

from _agent_tui_harness import (
    _SGR_RE,
    banner_count,
    isolated_models_path,
    last_screen,
    make_entries,
    screen_query,
    transcript,
    transcript_lines,
    wait_until,
)
from snow_agent.core import agent_loop
from snow_agent.core.agent_events import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelsConfig
from snow_agent.core.agent_recovery import PendingRequest, Recovery
from snow_agent.core.agent_session_store import SessionLock, SessionStore
from snow_agent.core.agent_sessions import open_or_resume_session
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.model_limits import LimitSignal
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.core.model_transport import ModelLimitError
from snow_agent.entrypoints import tui
from test_agent_loop import FakeAdapter, _final

PRIMER_MARKER = "PRIMER-MARKER-7f3a"
DETAILED_REPLY = "# Findings\n\n" + "A complete paragraph with **emphasis**.\n\n" * 16 + (
    "```python\nprint('end of answer')\n```"
)


class ScriptedPersistSession:
    """AgentSession double: keeps conversation_history like the real loop.

    The default script finishes each turn; the captured session's ``script``
    queues the strings ``"fail"`` / ``"wait"`` / ``"cancel"`` for the next
    turns. Failed and cancelled turns pop the turn's user message, mirroring
    the real loop's snapshot restore.
    """

    def __init__(
        self,
        entry: Any,
        tools: Any,
        thinking: Any = None,
        primer: str | None = None,
        initial_history: Any = (),
    ) -> None:
        self.entry = entry
        self.thinking = thinking
        self.script: list[str] = []
        self.turn_texts: list[str] = []
        self._cancel_event = asyncio.Event()
        self._primer_count = 0
        self._history: list[Any] = []
        if primer:
            self._primer_count = 1
            self._history.append(neutral_user_message(primer))
        self._history.extend(initial_history)

    @property
    def conversation_history(self) -> tuple[Any, ...]:
        return tuple(self._history[self._primer_count :])

    def switch_model(self, entry: Any, *, thinking: Any = None) -> None:
        self.entry = entry
        self.thinking = thinking

    def cancel(self) -> None:
        self._cancel_event.set()

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.turn_texts.append(user_text)
        self._history.append(neutral_user_message(user_text))
        self._cancel_event = asyncio.Event()
        step = self.script.pop(0) if self.script else "finish"
        if step in ("wait", "fail", "cancel"):
            if step == "wait":
                await self._cancel_event.wait()
            self._history.pop()  # the real loop restores the pre-turn snapshot
            if step == "fail":
                yield TurnFailed("model_auth_failed", "nope", ("check",), ())
            else:
                yield TurnCancelled(())
        else:
            if step == "detailed":
                yield ThinkingDelta("First reasoning line\nSecond reasoning line")
                yield TextDelta("Narration before running the tool.\n")
                yield ToolCallStarted("Bash", "call-1", {"command": "printf sample"})
                yield ToolCallFinished(
                    "Bash", "call-1", True,
                    result={"ok": True, "data": {"stdout": "sample", "exit_code": 0}},
                    duration_ms=350,
                )
                reply = DETAILED_REPLY
            else:
                reply = f"reply to {user_text}"
            self._history.append(NeutralMessage("assistant", (TextPart(text=reply),)))
            yield TurnFinished(reply, ())


def persist_factory(entry: Any, tools: Any, thinking: Any = None, initial_history: Any = ()):
    return ScriptedPersistSession(
        entry, tools, thinking, primer=PRIMER_MARKER, initial_history=initial_history
    )


def make_persist_app(
    tmp_path: Path,
    entries: tuple[Any, Any],
    entry: Any,
    workspace: Path,
    *,
    controller: Any = None,
    initial_history: Any = (),
    initial_turns: Any = (),
    total_turns: int = 0,
    startup_notes: Any = (),
) -> Any:
    def factory(entry: Any, tools: Any, thinking: Any = None, initial_history: Any = ()) -> Any:
        session = persist_factory(entry, tools, thinking, initial_history=initial_history)
        created.append(session)
        return session

    created: list[Any] = []
    app = tui.AgentTuiApp(
        entries=entries,
        entry=entry,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=factory,
        config_path=tmp_path / "models.yaml",
        persistence=controller,
        initial_history=initial_history,
        initial_turns=initial_turns,
        total_turns=total_turns,
        startup_notes=startup_notes,
        default_model_id=entries[0].id,
    )
    app.created_sessions = created
    return app


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return ws


def _session_config(entries: tuple[Any, Any], tmp_path: Path) -> ModelsConfig:
    return ModelsConfig(
        entries=entries, default_id=entries[0].id, config_path=tmp_path / "models.yaml"
    )


async def _run_two_turns(app: Any, pilot: Any, first: str, second: str) -> None:
    app._input.text = first
    app.submit_message(first)
    await wait_until(lambda: not app.turn_running, pilot)
    app._input.text = second
    app.submit_message(second)
    await wait_until(lambda: not app.turn_running, pilot)


def _seed_two_sessions(tmp_path: Path, workspace: Path, entries) -> tuple[str, str]:
    """One fresh chat controller that completes two turns, then closes."""
    config = _session_config(entries, tmp_path)
    opened = open_or_resume_session(
        config=config, model_id=None, cwd=str(workspace),
        session_id=None, continue_latest=False, mode="chat",
    )
    app = make_persist_app(tmp_path, entries, opened.entry, workspace, controller=opened.controller)
    try:
        async def scenario() -> None:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await _run_two_turns(app, pilot, "first question", "second question")

        asyncio.run(scenario())
        return opened.controller.session_id
    finally:
        opened.controller.close()


# ---- persistence across app instances -----------------------------------------------


def test_finished_turns_persist_and_a_new_app_replays_the_resume(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    sid = _seed_two_sessions(tmp_path, workspace, (first, second))
    store = SessionStore()
    meta = store.get_session_meta(sid)
    assert meta.turn_count == 2 and meta.message_count == 4

    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid,
        continue_latest=False, mode="chat",
    )
    assert opened.resumed is True
    assert len(opened.messages) == 4
    assert opened.total_turns == 2
    app = make_persist_app(
        tmp_path,
        (first, second),
        opened.entry,
        workspace,
        controller=opened.controller,
        initial_history=opened.messages,
        initial_turns=opened.turns,
        total_turns=opened.total_turns,
        startup_notes=opened.notes,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            text = transcript(app)
            assert f"resumed {sid} · 2 turns ·" in text
            assert "❯ first question" in text and "reply to first question" in text
            assert "❯ second question" in text and "reply to second question" in text
            assert "earlier turn(s) omitted" not in text
            # the restored conversation drives the model: primer + 4 messages
            session = app.created_sessions[0]
            texts = [
                part.text
                for msg in session._history
                for part in msg.parts
                if hasattr(part, "text")
            ]
            assert texts[0] == PRIMER_MARKER  # exactly one fresh primer
            assert texts.count(PRIMER_MARKER) == 1
            assert texts[1:] == [
                "first question", "reply to first question",
                "second question", "reply to second question",
            ]
            # _session_info shows the stored session with its turn count
            info = app._session_info()
            assert ("Session ID", f"{sid} · 2 turns") in info

            # a third turn appends to the restored history and commits
            app.submit_message("third question")
            await wait_until(lambda: not app.turn_running, pilot)
            texts = [
                part.text
                for msg in session._history
                for part in msg.parts
                if hasattr(part, "text")
            ]
            assert texts[-2:] == ["third question", "reply to third question"]
            meta = store.get_session_meta(sid)
            assert meta.turn_count == 3 and meta.message_count == 6

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_legacy_sessions_replay_all_turns_from_full_messages(
    tmp_path: Path, workspace: Path
) -> None:
    store = SessionStore()
    first, _second = make_entries(tmp_path)
    sid = "s-" + "e" * 16
    for index in range(5):
        user = f"question {index}\nsecond line " + "long input " * 30
        reply = f"reply {index}\n\n" + DETAILED_REPLY
        arguments = {"command": "printf legacy"}
        store.commit_turn(
            session_id=sid,
            cwd=str(workspace.resolve()),
            model_id=first.id,
            thinking=None,
            user_text=user,
            reply=reply,
            files=[],
            delta_messages=[
                neutral_user_message(user),
                NeutralMessage(
                    "assistant",
                    (
                        ThinkingPart("Legacy reasoning"),
                        TextPart("Before invoking Bash"),
                        ToolCallPart("legacy-call", "Bash", arguments, json.dumps(arguments)),
                    ),
                ),
                NeutralMessage("tool", (
                    ToolResultPart(
                        "legacy-call", "Bash",
                        json.dumps({"ok": False, "error": {
                            "code": "legacy_failure", "message": "Legacy result detail",
                        }}),
                    ),
                )),
                NeutralMessage("assistant", (TextPart(reply),)),
            ],
        )
    opened = open_or_resume_session(
        config=_session_config((first, _second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path,
        (first, _second),
        opened.entry,
        workspace,
        controller=opened.controller,
        initial_history=opened.messages,
        initial_turns=opened.turns,
        total_turns=opened.total_turns,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            lines = transcript_lines(app)
            joined = "\n".join(lines)
            for index in range(5):
                assert f"❯ question {index}" in joined
                assert f"reply {index}" in joined
            assert joined.count("long input") == 150
            assert joined.count("end of answer") == 5
            assert joined.count("Legacy reasoning") == 5
            assert joined.count("Before invoking Bash") == 5
            # the failed call is replayed as the outcome it was, not as an error
            assert joined.count("● Bash") == 5
            assert "✗" not in joined
            assert joined.count("Legacy result detail") == 5
            assert "earlier turn(s) omitted" not in joined

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_slash_resume_matches_original_styled_transcript(
    tmp_path: Path, workspace: Path
) -> None:
    entries = make_entries(tmp_path)
    opened = open_or_resume_session(
        config=_session_config(entries, tmp_path), model_id=None, cwd=str(workspace),
        session_id=None, continue_latest=False, mode="chat",
    )
    app = make_persist_app(tmp_path, entries, opened.entry, workspace, controller=opened.controller)

    async def scenario() -> None:
        async with app.run_test(size=(100, 65)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            banner = app.transcript_text
            for index in range(3):
                app.submit_message(f"original question {index}")
                await wait_until(lambda: not app.turn_running, pilot)
            app.created_sessions[0].script = ["detailed"]
            app.submit_message("show tool output\nwith a second input line")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.press("ctrl+o")  # Change rows still on the page after the turn saved.
            app._turn_tail.flush()
            app.toggle_final_only()
            app.created_sessions[0].script = ["detailed"]
            app.submit_message("final-only turn")
            await wait_until(lambda: not app.turn_running, pilot)
            app._turn_tail.flush()
            original = app.transcript_text[len(banner):]
            plain = _SGR_RE.sub("", original)
            assert original.count("end of answer") == 2
            assert plain.count("Total time: ") == 5
            assert plain.count("✓ Bash") == 1
            assert "Second reasoning line" in plain and "\x1b[" in original
            assert "with a second input line" in original
            sid = opened.controller.session_id
            app._input.text = "/new"
            await pilot.press("enter")
            app._input.text = f"/resume {sid}"
            await pilot.press("enter")
            await wait_until(lambda: f"resumed {sid}" in transcript(app), pilot)
            assert app._transcript_chunks[-1] == original

    asyncio.run(scenario())


def test_resume_includes_completed_goal_checks(tmp_path: Path, workspace: Path) -> None:
    entries = make_entries(tmp_path)
    opened = open_or_resume_session(
        config=_session_config(entries, tmp_path), model_id=None, cwd=str(workspace),
        session_id=None, continue_latest=False, mode="chat",
    )
    app = make_persist_app(tmp_path, entries, opened.entry, workspace, controller=opened.controller)

    async def scenario() -> None:
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            banner = app.transcript_text
            app._input.text = '/goal --no-review --check "printf verified" Test saved checks'
            await pilot.press("enter")
            await wait_until(
                lambda: "Goal achieved · All criteria passed" in transcript(app), pilot
            )
            await wait_until(lambda: not app.turn_running, pilot)
            original = app.transcript_text[len(banner):]
            assert "✓ check [1/1]" in _SGR_RE.sub("", original)
            assert original.count("Total time: ") == 1
            sid = opened.controller.session_id
            app._input.text = f"/resume {sid}"
            await pilot.press("enter")
            await wait_until(lambda: f"resumed {sid}" in transcript(app), pilot)
            assert app._transcript_chunks[-1] == original
            history = "".join(block.commit(120) for block in app._turn_tail.history_blocks)
            assert history.count("Total time: ") == 1

    asyncio.run(scenario())


def test_model_fallback_note_prints_on_startup(tmp_path: Path, workspace: Path) -> None:
    store = SessionStore()
    first, _second = make_entries(tmp_path)
    sid = "s-" + "f" * 16
    store.commit_turn(
        session_id=sid,
        cwd=str(workspace.resolve()),
        model_id="gone/removed-model",
        thinking=None,
        user_text="question",
        reply="reply",
        files=[],
        delta_messages=[
            neutral_user_message("question"),
            NeutralMessage("assistant", (TextPart(text="reply"),)),
        ],
    )
    opened = open_or_resume_session(
        config=_session_config((first, _second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid,
        continue_latest=False, mode="chat",
    )
    assert opened.model_fallback_from == "gone/removed-model"
    app = make_persist_app(
        tmp_path,
        (first, _second),
        opened.entry,
        workspace,
        controller=opened.controller,
        initial_history=opened.messages,
        initial_turns=opened.turns,
        total_turns=opened.total_turns,
        startup_notes=opened.notes,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            text = transcript(app)
            assert "model 'gone/removed-model' is no longer configured" in text
            assert "'gpt-6-luna'" in text and "(history preserved)" in text

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


# ---- slash commands ------------------------------------------------------------------


def test_sessions_command_lists_current_and_all_workspaces(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    sid = _seed_two_sessions(tmp_path, workspace, (first, second))
    other = tmp_path / "other"
    other.mkdir()
    store = SessionStore()
    store.commit_turn(
        session_id="s-" + "9" * 16,
        cwd=str(other.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="elsewhere",
        reply="reply elsewhere",
        files=[],
        delta_messages=[
            neutral_user_message("elsewhere"),
            NeutralMessage("assistant", (TextPart(text="reply elsewhere"),)),
        ],
    )
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=True, mode="chat",
    )
    assert opened.controller.session_id == sid
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(240, 24)) as pilot:
            await pilot.pause()
            app._input.text = "/sessions"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            options = app.screen.query_one("#session-picker-options", Static)
            content = str(options.content)
            assert "first question" in content
            assert "elsewhere" not in content
            assert "● " in content
            await pilot.press("escape")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)

            app._input.text = "/sessions all"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            options = app.screen.query_one("#session-picker-options", Static)
            content = str(options.content)
            assert "first question" in content
            assert "elsewhere" in content
            await pilot.press("escape")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_resume_by_id_switches_sessions_and_keeps_disk_state(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    sid_a = _seed_two_sessions(tmp_path, workspace, (first, second))
    store = SessionStore()
    sid_b = "s-" + "a" * 16
    store.commit_turn(
        session_id=sid_b,
        cwd=str(workspace.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="older conversation",
        reply="older reply",
        files=[],
        delta_messages=[
            neutral_user_message("older conversation"),
            NeutralMessage("assistant", (TextPart(text="older reply"),)),
        ],
    )
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid_a,
        continue_latest=False, mode="chat",
    )
    assert opened.controller.session_id == sid_a
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._input.text = f"/resume {sid_b}"
            await pilot.press("enter")
            await pilot.pause()
            text = transcript(app)
            assert f"resumed {sid_b} · 1 turns ·" in text
            assert "❯ older conversation" in text
            controller = app._chat.runtime._state.binding.persistence
            assert controller.session_id == sid_b and controller.persisted
            # the previously open session stays complete on disk
            meta = store.get_session_meta(sid_a)
            assert meta.turn_count == 2
            # the picker lists saved sessions; enter resumes the highlighted one
            app._input.text = "/resume"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            options = app.screen.query_one("#session-picker-options", Static)
            labels = str(options.content).splitlines()
            assert all(sid[:10] not in str(options.content) for sid in (sid_a, sid_b))
            current = next(label for label in labels if "older conversation" in label)
            assert "● " in current
            assert current.endswith("In use")
            counter = app.screen.query_one("#session-picker-status", Static)
            assert str(counter.content) == "1/2 · page 1/1"
            await pilot.press("o", "l", "d", "e", "r")  # filter to sid_b's title
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            text = transcript(app)
            assert f"resumed {sid_b} · 1 turns ·" in text

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_resume_browses_every_workspace_page_and_filters_older_sessions(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    store = SessionStore()
    long_title = "终端宽度用来展示会话标题" * 5
    total = 103

    def seed(number: int, cwd: Path, title: str, reply: str) -> str:
        sid = f"s-{number:016x}"
        store.commit_turn(
            session_id=sid, cwd=str(cwd), model_id=first.id, thinking=None,
            user_text=title, reply=reply, files=[],
            delta_messages=[
                neutral_user_message(title),
                NeutralMessage("assistant", (TextPart(text=reply),)),
            ],
        )
        return sid

    oldest = seed(1, workspace, "Oldest saved chat", "**Summary**\nFirst point\n- Needle")
    for number in range(2, total):
        seed(number, workspace, f"Saved chat {number}", "reply")
    seed(total, workspace, f"## 讨论\n**{long_title}**", "reply")
    child = workspace / "other"
    child.mkdir()
    seed(total + 1, child, "Other workspace chat", "Needle outside the workspace")
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(180, 14)) as pilot:
            app._input.text = "/resume"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            options = app.screen.query_one("#session-picker-options", Static)
            status = app.screen.query_one("#session-picker-status", Static)
            search = app.screen.query_one("#session-picker-search", Input)
            assert app.screen.size.height == 14
            assert options.region.width == 178
            assert len(str(options.content).splitlines()) == options.region.height == 10
            assert f"讨论 {long_title}" in str(options.content)
            assert "Other workspace chat" not in str(options.content)
            assert str(status.content) == "1/103 · page 1/11"
            assert app.screen.focused is search

            await pilot.press("right")
            assert str(status.content) == "11/103 · page 2/11"
            assert "❯   Saved chat 93" in str(options.content)
            await pilot.press("left")
            assert str(status.content) == "1/103 · page 1/11"
            await pilot.press(*(["down"] * 10))
            assert str(status.content) == "11/103 · page 2/11"
            await pilot.press("up")
            assert str(status.content) == "10/103 · page 1/11"
            await pilot.resize_terminal(100, 11)
            await pilot.pause()
            assert str(status.content) == "10/103 · page 2/15"
            assert len(str(options.content).splitlines()) == options.region.height == 7

            search.value = oldest
            await pilot.pause()
            assert str(options.content) == "No matching sessions"
            await pilot.press("enter")
            assert app.screen.focused is search
            search.value = "NEEDLE"
            await pilot.pause()
            assert str(status.content) == "1/1 · page 1/1"
            assert "Oldest saved chat" in str(options.content)
            await pilot.press("enter")
            await wait_until(
                lambda: app._chat.runtime._state.binding.persistence.session_id == oldest, pilot
            )
            assert "❯ Oldest saved chat" in transcript(app)

            app._input.text = "/resume"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert app._input.has_focus and not app._exit_window_open

            app._input.text = "/resume"
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            app.created_sessions[-1].script = ["wait"]
            app.submit_message("turn started while browsing")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert "Stop the turn (ctrl+c)" in transcript(app)
            assert app._chat.runtime._state.binding.persistence.session_id == oldest
            app._chat.request_stop()
            await wait_until(lambda: not app.turn_running, pilot)

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_new_and_clear_start_unsaved_sessions_and_keep_disk_state(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    sid = _seed_two_sessions(tmp_path, workspace, (first, second))
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=True, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._input.text = "/new"
            await pilot.press("enter")
            await pilot.pause()
            # the screen restarts on the banner, which names the kept session
            assert banner_count(app) == 2
            assert "model context reset" not in transcript(app)
            assert f"previous session {sid} kept on disk." in last_screen(app)
            controller = app._chat.runtime._state.binding.persistence
            assert controller.persisted is False
            assert controller.session_id != sid
            assert store.get_session_meta(sid).turn_count == 2  # untouched
            # a turn in the fresh session creates a NEW stored session
            app.submit_message("fresh start")
            await wait_until(lambda: not app.turn_running, pilot)
            new_sid = controller.session_id
            assert new_sid != sid
            assert store.get_session_meta(new_sid).turn_count == 1
            assert store.get_session_meta(sid).turn_count == 2
            # /clear behaves the same and names the kept session
            app._input.text = "/clear"
            await pilot.press("enter")
            await pilot.pause()
            assert banner_count(app) == 3
            assert f"previous session {new_sid} kept on disk." in last_screen(app)
            assert controller.persisted is False
            # /clear on an unsaved session prints no keep-note
            app._input.text = "/clear"
            await pilot.press("enter")
            await pilot.pause()
            assert banner_count(app) == 4
            assert "kept on disk" not in last_screen(app)

    store = SessionStore()
    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_session_switches_are_refused_while_running_or_queued(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.created_sessions[0].script = ["wait"]
            app.submit_message("slow turn")
            await wait_until(lambda: app.turn_running, pilot)
            app.submit_message("queued one")  # waits behind the running turn
            for command in ("/resume", "/new", "/clear", "/project"):
                before_sid = app._chat.runtime._state.binding.persistence.session_id
                app._input.text = command
                await pilot.press("enter")
                await pilot.pause()
                text = transcript(app)
                assert "Stop the turn (ctrl+c)" in text
                assert app._chat.runtime._state.binding.persistence.session_id == before_sid
            app._chat.request_stop()
            await wait_until(lambda: not app.turn_running, pilot)
            # the queued follow-up (paused after the stop) also blocks switches
            app._input.text = "/new"
            await pilot.press("enter")
            await pilot.pause()
            text = transcript(app)
            assert "recall pending messages (↑)" in text

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_failed_and_cancelled_turns_keep_uncommitted_input(tmp_path: Path, workspace: Path) -> None:
    first, second = make_entries(tmp_path)
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )
    store = SessionStore()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.created_sessions[0].script = ["fail"]
            app.submit_message("doomed")
            # scripted turns can run to completion inside one event-loop slice
            # and a submit right behind a turn parks until the FIFO
            # continuation runs, so waiting on turn_running edges is racy:
            # wait for the transcript / store evidence of the run itself
            await wait_until(lambda: "error[model_auth_failed]" in transcript(app), pilot)
            sid = opened.controller.session_id
            assert opened.controller.persisted
            saved = store.load_session(sid)
            assert saved.turn_count == saved.message_count == 0
            assert saved.title == "doomed" and saved.unfinished.state == "failed"
            assert saved.unfinished.error_code == "model_auth_failed"
            assert saved.unfinished.request.messages == (neutral_user_message("doomed"),)
            await _send(app, pilot, "/retry cancel")
            assert not opened.controller.persisted
            app.created_sessions[0].script = ["cancel"]
            app.submit_message("cancelled turn")
            await wait_until(lambda: "turn cancelled." in transcript(app), pilot)
            saved = store.load_session(sid)
            assert saved.turn_count == saved.message_count == 0
            assert saved.title == "cancelled turn" and saved.unfinished.state == "cancelled"
            assert saved.unfinished.request.user_text == "cancelled turn"
            await _send(app, pilot, "/retry cancel")
            assert store.get_session_meta(sid) is None
            # the next finished turn is the session's first stored turn
            app.submit_message("good turn")
            await wait_until(lambda: "reply to good turn" in transcript(app), pilot)
            meta = store.get_session_meta(sid)
            assert meta.turn_count == 1 and meta.message_count == 2
            assert meta.title == "good turn"

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_resume_errors_keep_current_session_and_lock(tmp_path: Path, workspace: Path) -> None:
    first, second = make_entries(tmp_path)
    sid = _seed_two_sessions(tmp_path, workspace, (first, second))
    other = tmp_path / "other"
    other.mkdir()
    store = SessionStore()
    other_sid = "s-" + "b" * 16
    store.commit_turn(
        session_id=other_sid,
        cwd=str(other.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="bound elsewhere",
        reply="reply",
        files=[],
        delta_messages=[
            neutral_user_message("bound elsewhere"),
            NeutralMessage("assistant", (TextPart(text="reply"),)),
        ],
    )
    locked_sid = "s-" + "c" * 16
    store.commit_turn(
        session_id=locked_sid,
        cwd=str(workspace.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="held elsewhere",
        reply="reply",
        files=[],
        delta_messages=[
            neutral_user_message("held elsewhere"),
            NeutralMessage("assistant", (TextPart(text="reply"),)),
        ],
    )
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid,
        continue_latest=False, mode="chat",
    )
    occupant = SessionLock(locked_sid)
    occupant.acquire(mode="chat")
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            # another workspace: refused with the bound path in the message
            app._input.text = f"/resume {other_sid}"
            await pilot.press("enter")
            await pilot.pause()
            text = transcript(app)
            assert "session_cwd_mismatch" in text
            assert app._chat.runtime._state.binding.persistence.session_id == sid
            assert app._chat.runtime._state.binding.persistence.lock is not None
            # a held session: refused with session_in_use
            app._input.text = f"/resume {locked_sid}"
            await pilot.press("enter")
            await pilot.pause()
            text = transcript(app)
            assert "session_in_use" in text
            assert app._chat.runtime._state.binding.persistence.session_id == sid
            # resuming the session we already hold is a harmless re-open
            app._input.text = f"/resume {sid}"
            await pilot.press("enter")
            await pilot.pause()
            await wait_until(lambda: f"resumed {sid}" in transcript(app), pilot)
            assert app._chat.runtime._state.binding.persistence.session_id == sid
            # the current session still works end to end
            app.submit_message("still here")
            await wait_until(lambda: not app.turn_running, pilot)
            assert store.get_session_meta(sid).turn_count == 3

    try:
        asyncio.run(scenario())
    finally:
        occupant.release()
        opened.controller.close()


def test_model_switch_persists_for_stored_sessions(tmp_path: Path, workspace: Path) -> None:
    first, second = make_entries(tmp_path)
    sid = _seed_two_sessions(tmp_path, workspace, (first, second))
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=sid,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace,
        controller=opened.controller, initial_history=opened.messages,
        initial_turns=opened.turns, total_turns=opened.total_turns,
    )
    store = SessionStore()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert app._chat.switch_model(second, None) is True
            await pilot.pause()
            meta = store.get_session_meta(sid)
            assert meta.model_id == second.id
            # switching back with a thinking choice persists it too
            from snow_agent.core.agent_models import ThinkingChoice

            choice = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
            assert app._chat.switch_model(first, choice) is True
            await pilot.pause()
            meta = store.get_session_meta(sid)
            assert meta.model_id == first.id
            assert meta.thinking is not None and meta.thinking.effort == "high"

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def _recovering_app(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, script: list
) -> tuple[Any, FakeAdapter]:
    """The real app on real sessions over the real loop and session store.

    The scripted model fails the first request on a quota limit; later
    requests answer, whichever model the session switched to.
    """
    first, second = make_entries(tmp_path)
    fake = FakeAdapter(script)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: AgentSession(
            entry, tools, thinking=thinking
        ),
        config_path=isolated_models_path(tmp_path, first, second),
        persistence=opened.controller,
        default_model_id=first.id,
    )
    return app, fake


async def _send(app: Any, pilot: Any, text: str) -> None:
    app.query_one("#input", TextArea).text = text
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


def test_ctrl_c_converts_paused_limit_and_next_message_resumes_directly(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = make_entries(tmp_path)
    app, fake = _recovering_app(
        tmp_path, workspace, monkeypatch,
        [ModelLimitError(LimitSignal("budget"), first, 429), _final("completed now")],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await _send(app, pilot, "first task")
            assert app.request_paused
            await pilot.press("ctrl+c")
            sid = app._chat.session_id
            saved = SessionStore().load_session(sid)
            assert saved.pending is None and saved.unfinished.state == "limit_cancelled"
            assert len(fake.requests) == 1 and not app.pending_items
            await _send(app, pilot, "keep the edits")
            assert not app.pending_items and len(fake.requests) == 2
            assert fake.requests[-1]["history"][-1]["content"] == "keep the edits"
            saved = SessionStore().load_session(sid)
            assert saved.turn_count == 1 and saved.unfinished is None
            assert saved.title == "first task" and "completed now" in transcript(app)

    asyncio.run(scenario())


def test_unfinished_replay_keeps_tool_details_across_new_and_resume(
    tmp_path: Path, workspace: Path,
) -> None:
    from snow_agent.core.agent_unfinished import UnfinishedTurn
    from test_agent_tui_ctrl_o import _full_buffer_plain

    entries = make_entries(tmp_path)
    sid = "s-" + "a" * 16
    arguments = {"command": "pytest -q"}
    result = {"ok": True, "data": {"exit_code": 0, "stdout": "7 passed\n", "stderr": ""}}
    messages = (
        neutral_user_message("verify changes"),
        NeutralMessage("assistant", (
            TextPart("Checking files."),
            ToolCallPart("c1", "Bash", arguments, json.dumps(arguments)),
        )),
        NeutralMessage("tool", (ToolResultPart("c1", "Bash", json.dumps(result)),)),
    )
    pending = PendingRequest(None, messages, (), "verify changes", "auto")
    SessionStore().save_unfinished_turn(
        sid, cwd=str(workspace), worktree=None,
        unfinished=UnfinishedTurn("running", pending, entries[0].id, None),
    )
    opened = open_or_resume_session(
        config=_session_config(entries, tmp_path), model_id=None, cwd=str(workspace),
        session_id=None, continue_latest=True, mode="chat",
    )
    app = make_persist_app(tmp_path, entries, opened.entry, workspace, controller=opened.controller)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            assert not app.created_sessions[0].turn_texts
            text = transcript(app)
            assert f"resumed {sid} · 0 turns" in text
            assert "verify changes" in text and "Checking files." in text
            assert "Turn interrupted · not committed." in text and "incomplete_turn" not in text
            await pilot.press("ctrl+o")
            assert "7 passed" in _full_buffer_plain(app)
            await _send(app, pilot, "/new")
            assert SessionStore().load_session(sid).unfinished is not None
            await _send(app, pilot, f"/resume {sid}")
            await wait_until(lambda: app._chat.session_id == sid, pilot)
            await pilot.press("ctrl+o")
            assert "7 passed" in _full_buffer_plain(app)
            assert not app.created_sessions[-1].turn_texts

    asyncio.run(scenario())


def test_second_enter_steers_and_resumes_a_paused_model_request(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused request resumes only after a queued draft is promoted."""
    first, _second = make_entries(tmp_path)
    app, fake = _recovering_app(
        tmp_path, workspace, monkeypatch,
        [ModelLimitError(LimitSignal("budget"), first, 429), _final("resumed answer")],
    )
    try:
        async def scenario() -> None:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await _send(app, pilot, "original task")
                assert app.request_paused and not app.turn_running
                assert "error[model_quota_exhausted]" in transcript(app)
                assert app._chat.inbox_paused
                await _send(app, pilot, "continue")
                assert app.request_paused and len(fake.requests) == 1
                assert [item.text for item in app.pending_queues] == ["continue"]
                await pilot.press("enter")
                await wait_until(lambda: not app.turn_running, pilot)
                assert not app.pending_items and not app.request_paused
                assert "❯ continue" in transcript(app).splitlines()
                assert "resumed answer" in transcript(app)
                assert [
                    [message["content"] for message in request["history"]]
                    for request in fake.requests
                ] == [["original task"], ["original task", "continue"]]
                sid = app._chat.runtime._state.binding.persistence.session_id
                assert SessionStore().load_session(sid).pending is None

        asyncio.run(scenario())
    finally:
        app._chat.runtime._state.binding.persistence.close()


def test_model_switch_keeps_the_paused_request_and_drops_its_deadline(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaving an exhausted model is allowed: the request follows, unbound."""
    first, second = make_entries(tmp_path)
    app, fake = _recovering_app(tmp_path, workspace, monkeypatch, [_final("resumed answer")])
    pending = PendingRequest(
        Recovery(
            "minute", time.time() + 3600, short_attempts=2, short_seconds=120,
            deferred=("minute",),
        ),
        (neutral_user_message("original task"),), (), "original task", "auto",
    )
    try:
        async def scenario() -> None:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                app._chat.runtime._state.binding.persistence.save_pending(pending)
                app._chat.runtime._state.inputs.inbox_paused = True
                assert app._chat.switch_model(second, None) is True
                assert app.request_paused
                assert app._chat.pending_request.recovery == Recovery("minute")
                sid = app._chat.runtime._state.binding.persistence.session_id
                assert SessionStore().get_session_meta(sid).model_id == second.id
                stored = SessionStore().load_session(sid).pending
                assert stored is not None and stored.recovery.retry_at is None
                await _send(app, pilot, "continue")
                await pilot.press("enter")
                await wait_until(lambda: not app.turn_running, pilot)
                assert app.current_entry.id == second.id
                assert "retry at" not in transcript(app)
                assert "resumed answer" in transcript(app)
                assert [
                    [message["content"] for message in request["history"]]
                    for request in fake.requests
                ] == [["original task", "continue"]]

        asyncio.run(scenario())
    finally:
        app._chat.runtime._state.binding.persistence.close()


def test_unsaved_session_info_and_close_releases_the_lock(
    tmp_path: Path, workspace: Path
) -> None:
    first, second = make_entries(tmp_path)
    opened = open_or_resume_session(
        config=_session_config((first, second), tmp_path),
        model_id=None, cwd=str(workspace), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, workspace, controller=opened.controller
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            info = app._session_info()
            assert ("Session ID", f"{opened.controller.session_id} · Unsaved") in info
            sid = opened.controller.session_id
            await _send(app, pilot, f"/resume {sid}")
            await wait_until(lambda: f"resumed {sid}" in transcript(app), pilot)
            assert "session_not_found" not in transcript(app)
            assert app._chat.session_id == sid and SessionStore().get_session_meta(sid) is None

    try:
        asyncio.run(scenario())
    finally:
        # on_unmount ran ChatSession.shutdown() -> persistence.close(): the
        # lock is gone and the fresh session can open again immediately.
        reopened = open_or_resume_session(
            config=_session_config((first, second), tmp_path),
            model_id=None, cwd=str(workspace), session_id=None,
            continue_latest=False, mode="chat",
        )
        assert reopened.controller.lock is None
        reopened.controller.close()
        opened.controller.close()


# ---- real PTY end-to-end regression (e2e) -----------------------------------------------

@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_sessions_pty_resume_across_processes(tmp_path: Path) -> None:
    """Process 1 chats, exits; process 2 `agent chat --continue` replays and continues."""
    from test_agent_first_run_e2e import (
        _ENTER,
        LocalEndpoints,
        PtyCli,
        _chat_env,
        _last_user_content,
        _press,
        _wait_chat_requests,
        _wait_reply,
    )

    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _press(cli, "hello persistence", _ENTER)
        _wait_chat_requests(endpoints, 1)
        _wait_reply(cli, "echo: hello persistence (done)")
        # exit: idle ctrl+c opens the quit window, the second confirms
        _press(cli, "\x03", "\x03")
        assert cli.wait_exit(timeout=10.0) == 0
    finally:
        cli.close()

    store = SessionStore(base_dir=config_dir)
    sessions = store.list_sessions()["sessions"]
    assert len(sessions) == 1
    sid = sessions[0].session_id

    cli2 = PtyCli(["agent", "chat", "--continue"], env=env, cwd=workspace)
    try:
        cli2.wait_for(f"resumed {sid}")
        cli2.wait_for("echo: hello persistence (done)")
        cli2.wait_for("Message Snow")
        raw = cli2.raw_output()
        screen = cli2.screen_text()
        assert f"resumed {sid}" in screen
        assert "❯ hello persistence" in screen
        assert "echo: hello persistence (done)" in screen
        # inline contract: no alternate screen is ever entered
        assert b"\x1b[?1049h" not in raw
        # the second request carries the restored conversation with one primer
        _press(cli2, "and once more", _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_reply(cli2, "echo: and once more (done)")
        body = endpoints.chat_requests[1]
        contents = [
            message.get("content")
            for message in body["messages"]
            if isinstance(message.get("content"), str)
        ]
        assert contents.count("hello persistence") == 1
        assert "echo: hello persistence (done)" in contents
        assert _last_user_content(endpoints) == "and once more"
        primer_texts = [c for c in contents if c.startswith("Workspace: ")]
        assert len(primer_texts) == 1
        _press(cli2, "\x03", "\x03")
        assert cli2.wait_exit(timeout=10.0) == 0
    finally:
        cli2.close()
        endpoints.stop()


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_sessions_pty_in_use_refusal_and_recovery(tmp_path: Path) -> None:
    """An open chat holds the session: `agent run --session` fails, then recovers."""
    from test_agent_first_run_e2e import (
        _ENTER,
        LocalEndpoints,
        PtyCli,
        _chat_env,
        _press,
        _wait_chat_requests,
        _wait_reply,
    )

    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)

    # Seed one stored session via a one-shot run.
    seed = subprocess.run(
        [
            sys.executable, "-m", "snow_agent", "agent", "run",
            "seed turn", "--json",
        ],
        capture_output=True, text=True, env={**os.environ, **env}, cwd=workspace,
        timeout=60,
    )
    assert seed.returncode == 0, seed.stderr[-500:]
    sid = json.loads(seed.stdout)["session_id"]

    holder = PtyCli(["agent", "chat", "--session", sid], env=env, cwd=workspace)
    try:
        holder.wait_for("/workspace")
        blocked = subprocess.run(
            [
                sys.executable, "-m", "snow_agent", "agent", "run",
                "--session", sid, "blocked attempt", "--json",
            ],
            capture_output=True, text=True, env={**os.environ, **env}, cwd=workspace,
            timeout=60,
        )
        assert blocked.returncode == 1
        payload = json.loads(blocked.stdout)
        assert payload["error"]["code"] == "session_in_use"
        # the holder keeps working meanwhile
        _press(holder, "still working", _ENTER)
        _wait_chat_requests(endpoints, 1)
        _wait_reply(holder, "echo: still working (done)")
        # exit the holder: ctrl+c twice
        _press(holder, "\x03", "\x03")
        assert holder.wait_exit(timeout=10.0) == 0
    finally:
        holder.close()

    retry = subprocess.run(
        [
            sys.executable, "-m", "snow_agent", "agent", "run",
            "--session", sid, "after release", "--json",
        ],
        capture_output=True, text=True, env={**os.environ, **env}, cwd=workspace,
        timeout=60,
    )
    assert retry.returncode == 0, retry.stderr[-500:]
    payload = json.loads(retry.stdout)
    assert payload["session_id"] == sid
    endpoints.stop()


# ---- chat session factory keyword forwarding -----------------------------------


def test_call_factory_passes_history_and_session_id_when_accepted():
    from snow_agent.core.agent_runtime.session.assembly import call_session_factory

    def factory(entry, tools, thinking, initial_history=(), session_id=None):
        return (entry, tools, thinking, initial_history, session_id)

    assert call_session_factory(
        factory, "e", "t", thinking="th", initial_history=("h",), session_id="s-1"
    ) == (
        "e",
        "t",
        "th",
        ("h",),
        "s-1",
    )


def test_call_factory_skips_rejected_kwargs():
    from snow_agent.core.agent_runtime.session.assembly import call_session_factory

    def factory(entry, tools, thinking=None):
        return (entry, tools, thinking)

    assert call_session_factory(
        factory, "e", "t", thinking="th", initial_history=("h",), session_id="s-1"
    ) == ("e", "t", "th")


def test_call_factory_empty_history_passes_no_extra_kwargs():
    from snow_agent.core.agent_runtime.session.assembly import call_session_factory

    def factory(entry, tools, thinking, initial_history=(), session_id=None):
        return (entry, tools, thinking, initial_history, session_id)

    assert call_session_factory(factory, "e", "t", thinking="th") == ("e", "t", "th", (), None)


# ---- resume picker running spinner & elapsed timer across re-attach ----------


def test_session_picker_animates_running_session_without_running_text():
    from textual.app import App
    from textual.widgets import Static

    from snow_agent.entrypoints.agent_tui.session_picker import SessionPickerScreen
    from snow_agent.entrypoints.agent_tui.status import SPINNER_FRAMES

    sessions = [
        {
            "session_id": "s-running",
            "title": "active task",
            "updated_at": "2026-12-26T14:07:00+00:00",
            "turn_count": 4,
            "live": "running",
        },
        {
            "session_id": "s-idle",
            "title": "older task",
            "updated_at": "2026-12-26T13:31:00+00:00",
            "turn_count": 2,
        },
    ]

    class Host(App[None]):
        pass

    async def scenario() -> None:
        app = Host()
        async with app.run_test(size=(80, 12)) as pilot:
            picker = SessionPickerScreen(sessions, "s-running", lambda: None)
            await app.push_screen(picker)
            await pilot.pause()

            options = picker.query_one("#session-picker-options", Static)
            first_text = options.content.plain
            assert "running" not in first_text
            assert SPINNER_FRAMES[0] in first_text

            picker._spin()
            second_text = options.content.plain
            assert "running" not in second_text
            assert SPINNER_FRAMES[1] in second_text

            assert picker._spinner_timer is not None
            await app.pop_screen()
            await pilot.pause()
            assert picker._spinner_timer is None

    asyncio.run(scenario())


def test_session_picker_keeps_static_text_for_non_running_live_states():
    from snow_agent.entrypoints.agent_tui.session_picker import format_sessions_listing

    rows = format_sessions_listing(
        [
            {
                "session_id": "s-bg",
                "title": "bg task",
                "updated_at": "2026-12-26T14:07:00+00:00",
                "turn_count": 1,
                "live": "background",
            },
            {
                "session_id": "s-wait",
                "title": "wait task",
                "updated_at": "2026-12-26T14:06:00+00:00",
                "turn_count": 2,
                "live": "waiting",
            },
            {
                "session_id": "s-run",
                "title": "run task",
                "updated_at": "2026-12-26T14:05:00+00:00",
                "turn_count": 3,
                "live": "running",
            },
        ],
        width=80,
    )
    plain = "\n".join(row.plain for row in rows)
    assert "background" in plain
    assert "waiting" in plain
    assert "running" in plain


def test_reattached_hosted_session_preserves_turn_elapsed_and_total_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from snow_agent.core.agent_events import TurnFinished
    from snow_agent.core.agent_runtime import (
        SessionInfo,
        SessionSwitched,
        TurnEventObserved,
        TurnStarted,
    )
    from snow_agent.entrypoints.agent_tui.session import ChatSession

    first, _ = make_entries(tmp_path)
    shown_totals: list[float] = []

    class FakePresentation:
        def begin_turn(self, text: str) -> None:
            pass

        def show_total_time(self, elapsed: float) -> None:
            shown_totals.append(elapsed)

        def finish_turn(self) -> None:
            pass

        def settle_steers(self) -> None:
            pass

        async def show_event(self, event: Any) -> None:
            pass

    class FakeHostedRuntime:
        hosted = True

        def __init__(self) -> None:
            self.session_id = "s-a"
            self.cwd = tmp_path
            self.entry = first
            self.thinking = None
            self.turn_running = True
            self.goal_running = False
            self.turn_elapsed: float | None = 45.0
            self.replaying = True
            self._observers: list[Any] = []

        def subscribe(self, observer: Any):
            self._observers.append(observer)
            return lambda: self._observers.remove(observer)

        def emit(self, event: Any):
            return self._observers[0](event)

    now = [100.0]
    monkeypatch.setattr(
        "snow_agent.entrypoints.agent_tui.session.monotonic", lambda: now[0]
    )

    runtime = FakeHostedRuntime()
    chat = ChatSession(
        runtime=runtime,
        presentation=FakePresentation(),
        transcript=None,
        changed=lambda: None,
        exit_chat=lambda: None,
    )
    assert chat._turn_started_at == pytest.approx(55.0)

    # Simulate switching away and back to the still-running session.
    now[0] = 110.0
    runtime.turn_elapsed = 55.0
    runtime.replaying = True
    info = SessionInfo(
        session_id="s-a",
        cwd=tmp_path,
        entry=first,
        thinking=None,
        persisted=True,
        resumed=True,
        turn_count=1,
    )
    runtime.emit(SessionSwitched("s-a", info, "s-b", True, "resume"))
    assert chat._turn_started_at == pytest.approx(55.0)

    # Replayed TurnStarted must not reset the timer to "now".
    runtime.emit(TurnStarted("s-a", 1, "work", "user"))
    assert chat._turn_started_at == pytest.approx(55.0)

    # Replay ends; turn completes 11s later -> Total time is 66s, not 11s.
    runtime.replaying = False
    now[0] = 121.0
    asyncio.run(runtime.emit(TurnEventObserved("s-a", 1, TurnFinished("done", ()), first.id)))
    assert shown_totals == [pytest.approx(66.0)]

    # Subsequent live turn starts cleanly from 0s.
    now[0] = 130.0
    runtime.emit(TurnStarted("s-a", 2, "next", "user"))
    assert chat._turn_started_at == pytest.approx(130.0)
    now[0] = 134.0
    asyncio.run(runtime.emit(TurnEventObserved("s-a", 2, TurnFinished("ok", ()), first.id)))
    assert shown_totals == [pytest.approx(66.0), pytest.approx(4.0)]


def test_status_bar_timer_uses_hosted_turn_elapsed_on_attach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from snow_agent.entrypoints.agent_tui.session import ChatSession

    first, second = make_entries(tmp_path)
    app = make_persist_app(
        tmp_path,
        (first, second),
        first,
        tmp_path,
        controller=None,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            # Simulate attaching to a hosted session whose turn has already run 45s.
            monkeypatch.setattr(ChatSession, "turn_running", property(lambda _self: True))
            monkeypatch.setattr(ChatSession, "turn_elapsed", property(lambda _self: 45.2))
            app._active_since = None
            app._update_status()
            assert "0:45" in app._status_widget.content.plain if hasattr(app._status_widget.content, "plain") else "0:45" in str(app._status_widget.content)

    asyncio.run(scenario())
