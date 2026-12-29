"""Tests for ``/fork`` command, ``ForkPickerScreen`` modal, and post-fork replay."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Input, Static

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    transcript,
    wait_until,
)
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_runtime import SessionInfo
from snow_agent.core.agent_session_store import ReplayTurn, SessionStore
from snow_agent.core.agent_sessions import open_or_resume_session
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import NeutralMessage, TextPart, neutral_user_message
from snow_agent.entrypoints.agent_tui.commands import CHAT_COMMANDS
from snow_agent.entrypoints.agent_tui.fork_picker import (
    ForkPickerScreen,
    filter_fork_turns,
    format_fork_expanded,
    format_fork_hint,
    format_fork_meta,
    format_fork_preview,
    format_fork_row,
    format_fork_status,
)
from test_agent_sessions_tui import _session_config, make_persist_app


@dataclass(frozen=True)
class FakeForkTurn:
    """Test double matching ``ForkTurnItem`` fields."""

    turn_no: int
    model_id: str
    user_preview: str
    reply_preview: str
    user_text: str
    reply_text: str
    tool_call_count: int = 0
    files: tuple[dict[str, str], ...] = ()
    created_at: str = "2026-12-28T10:15:00+00:00"


def _sample_turns(count: int = 5) -> list[FakeForkTurn]:
    turns: list[FakeForkTurn] = []
    for i in range(1, count + 1):
        turns.append(
            FakeForkTurn(
                turn_no=i,
                model_id="anthropic/claude-sonnet-4",
                user_preview=f"Task {i} short prompt",
                reply_preview=f"Completed step {i} summary",
                user_text=f"Task {i} full prompt with extra detail number {i}.",
                reply_text=(
                    f"Completed step {i} with detailed explanation.\n"
                    f"Second line of answer for turn {i}.\n"
                    f"Third line of answer for turn {i}."
                ),
                tool_call_count=i - 1,
                files=(
                    ({"path": f"src/module_{i}.py", "change": "modified"},)
                    if i % 2 == 0
                    else ()
                ),
                created_at=f"2026-12-28T10:{10 + i:02d}:00+00:00",
            )
        )
    return turns


class _PickerHostApp(App[None]):
    """Minimal Textual host app for exercising ``ForkPickerScreen`` in isolation."""

    def __init__(
        self,
        turns: list[FakeForkTurn],
        *,
        session_id: str = "s-abcdef123456",
        running_bg_count: int = 0,
    ) -> None:
        super().__init__()
        self._turns = turns
        self._session_id = session_id
        self._running_bg_count = running_bg_count
        self.cancel_window_calls = 0
        self.result: Any = "UNSET"

    def compose(self) -> ComposeResult:
        yield Static("host")

    def on_mount(self) -> None:
        self.push_screen(
            ForkPickerScreen(
                self._turns,
                self._session_id,
                self._cancel_window,
                running_bg_count=self._running_bg_count,
            ),
            self._record,
        )

    def _cancel_window(self) -> None:
        self.cancel_window_calls += 1

    def _record(self, value: int | None) -> None:
        self.result = value


# ---- pure helper unit tests ------------------------------------------------


def test_fork_command_registered_in_chat_commands() -> None:
    cmd = next((c for c in CHAT_COMMANDS if c["name"] == "/fork"), None)
    assert cmd is not None
    assert cmd["action"] == "_command_fork"
    assert cmd["usage"] == "/fork [TURN]"
    assert cmd["completion"] == "/fork "
    assert cmd["description"] == "branch this session up to a chosen turn into a new chat"


def test_format_fork_status_variants() -> None:
    assert format_fork_status(3, 5) == "3/5 · keeps turns 1–3 (drops 2)"
    assert format_fork_status(5, 5) == "5/5 · copies all 5 turns"
    assert format_fork_status(1, 1) == "1/1 · copies all 1 turn"
    assert format_fork_status(None, 5) == "0/5 matching"
    assert format_fork_status(None, 0) == "0 turns"


def test_filter_fork_turns_matches_prompt_reply_file_and_number() -> None:
    turns = [
        FakeForkTurn(
            turn_no=1,
            model_id="gpt-6",
            user_preview="Init repo",
            reply_preview="Done",
            user_text="Initialize project skeleton",
            reply_text="Created base layout",
            files=({"path": "pyproject.toml", "change": "created"},),
        ),
        FakeForkTurn(
            turn_no=2,
            model_id="gpt-6",
            user_preview="Fix auth",
            reply_preview="Patched token check",
            user_text="Fix auth token validation in middleware",
            reply_text="Updated JWT verifier",
            files=({"path": "src/auth_token.py", "change": "modified"},),
        ),
        FakeForkTurn(
            turn_no=12,
            model_id="gpt-6",
            user_preview="Add docs",
            reply_preview="Wrote README",
            user_text="Document CLI options",
            reply_text="README updated with examples",
        ),
    ]
    assert [t.turn_no for t in filter_fork_turns(turns, "")] == [1, 2, 12]
    assert [t.turn_no for t in filter_fork_turns(turns, "auth token")] == [2]
    assert [t.turn_no for t in filter_fork_turns(turns, "jwt")] == [2]
    assert [t.turn_no for t in filter_fork_turns(turns, "pyproject.toml")] == [1]
    assert [t.turn_no for t in filter_fork_turns(turns, "#2")] == [2]
    assert [t.turn_no for t in filter_fork_turns(turns, "#12")] == [12]
    assert [t.turn_no for t in filter_fork_turns(turns, "12")] == [12]
    assert filter_fork_turns(turns, "nonexistent") == []


def test_format_fork_row_cutoff_states_and_width_clipping() -> None:
    turns = _sample_turns(3)
    included = format_fork_row(turns[0], cutoff=2, width=78, num_width=2, tool_col_width=7)
    selected = format_fork_row(turns[1], cutoff=2, width=78, num_width=2, tool_col_width=7)
    excluded = format_fork_row(turns[2], cutoff=2, width=78, num_width=2, tool_col_width=7)

    assert included.plain.startswith("  │ #1")
    assert selected.plain.startswith("❯ ✂ #2")
    assert excluded.plain.startswith("    #3")
    assert "1 tool" in selected.plain
    assert "2 tools" in excluded.plain
    assert "↳" in selected.plain

    # Narrow terminal must not exceed width.
    narrow = format_fork_row(turns[1], cutoff=2, width=32, num_width=2, tool_col_width=7)
    assert cell_len(narrow.plain) <= 32


def test_format_fork_meta_omits_zero_counts_and_strips_provider() -> None:
    turn_empty = FakeForkTurn(
        turn_no=1,
        model_id="openai/gpt-6-luna",
        user_preview="hi",
        reply_preview="hello",
        user_text="hi",
        reply_text="hello",
        tool_call_count=0,
        files=(),
        created_at="2026-12-28T10:05:00+00:00",
    )
    meta_empty = format_fork_meta(turn_empty).plain
    assert "Turn #1" in meta_empty
    assert "gpt-6-luna" in meta_empty
    assert "openai/" not in meta_empty
    assert "tool" not in meta_empty
    assert "file" not in meta_empty

    turn_full = FakeForkTurn(
        turn_no=4,
        model_id="anthropic/claude-sonnet-4",
        user_preview="edit",
        reply_preview="done",
        user_text="edit",
        reply_text="done",
        tool_call_count=1,
        files=(
            {"path": "a.py", "change": "modified"},
            {"path": "b.py", "change": "created"},
        ),
        created_at="2026-12-28T10:05:00+00:00",
    )
    meta_full = format_fork_meta(turn_full).plain
    assert "Turn #4" in meta_full
    assert "claude-sonnet-4" in meta_full
    assert "1 tool" in meta_full
    assert "2 files" in meta_full


def test_format_fork_preview_standard_and_short_terminal() -> None:
    turn = _sample_turns(2)[1]
    standard = format_fork_preview(turn, width=78, height=24).plain
    assert "Turn #2" in standard
    assert "You:   " in standard
    assert "Agent: " in standard

    short = format_fork_preview(turn, width=78, height=12).plain
    short_lines = short.splitlines()
    assert len(short_lines) == 2
    assert short_lines[0].startswith("You:   ")
    assert short_lines[1].startswith("Agent: ")
    assert "Turn #2" not in short

    assert format_fork_preview(None, width=78, height=24).plain == "No turn selected."


def test_format_fork_expanded_includes_full_text_and_files() -> None:
    turn = FakeForkTurn(
        turn_no=2,
        model_id="openai/gpt-6",
        user_preview="short",
        reply_preview="short",
        user_text="Full prompt line 1\nFull prompt line 2",
        reply_text="Full reply line 1\nFull reply line 2",
        tool_call_count=3,
        files=(
            {"path": "src/a.py", "change": "modified"},
            {"path": "tests/test_a.py", "change": "created"},
        ),
    )
    expanded = format_fork_expanded(turn).plain
    assert "Turn #2" in expanded
    assert "Full prompt line 2" in expanded
    assert "Full reply line 2" in expanded
    assert "Files changed (2):" in expanded
    assert "src/a.py (modified)" in expanded
    assert "tests/test_a.py (created)" in expanded


def test_format_fork_hint_variants_and_bg_warning() -> None:
    normal = format_fork_hint(3, expanded=False, filtering=False, running_bg_count=0).plain
    assert normal == "↑/↓ select · space expand · enter fork turns 1–3 · esc cancel"

    typing = format_fork_hint(3, expanded=False, filtering=True, running_bg_count=1).plain
    assert "tab expand" in typing
    assert "1 bg cmd will stop" in typing

    multi_bg = format_fork_hint(3, expanded=False, filtering=False, running_bg_count=2).plain
    assert "2 bg cmds will stop" in multi_bg

    expanded = format_fork_hint(3, expanded=True, filtering=False, running_bg_count=0).plain
    assert expanded == "↑/↓ scroll · space/esc back · enter fork turns 1–3"


# ---- ForkPickerScreen pilot interaction tests ------------------------------


def test_picker_defaults_to_last_turn_and_enter_forks_immediately() -> None:
    turns = _sample_turns(20)
    app = _PickerHostApp(turns, session_id="s-1234567890abcd")

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)
            assert isinstance(screen.focused, Input)

            status = screen.query_one("#fork-picker-status", Static).render().plain
            assert status == "20/20 · copies all 20 turns"

            # Last turn #20 must be scrolled into view on mount.
            options_text = screen.query_one("#fork-picker-options", Static).render().plain
            assert "❯ ✂ #20" in options_text

            # Enter immediately dismisses with turn 20 (no confirmation dialog).
            await pilot.press("enter")
            await pilot.pause()
            assert app.result == 20

    asyncio.run(scenario())


def test_picker_navigation_updates_cutoff_and_preview() -> None:
    turns = _sample_turns(5)
    app = _PickerHostApp(turns, running_bg_count=2)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)

            # Move up twice: #5 -> #4 -> #3
            await pilot.press("up", "up")
            await pilot.pause()

            # Filter input keeps focus while navigating.
            assert isinstance(screen.focused, Input)

            status = screen.query_one("#fork-picker-status", Static).render().plain
            assert status == "3/5 · keeps turns 1–3 (drops 2)"

            options_text = screen.query_one("#fork-picker-options", Static).render().plain
            assert "  │ #1" in options_text
            assert "  │ #2" in options_text
            assert "❯ ✂ #3" in options_text
            assert "    #4" in options_text
            assert "    #5" in options_text

            preview_text = screen.query_one("#fork-picker-preview", Static).render().plain
            assert "Turn #3" in preview_text
            assert "Task 3 full prompt" in preview_text

            hint_text = screen.query_one("#fork-picker-hint", Static).render().plain
            assert "enter fork turns 1–3" in hint_text
            assert "2 bg cmds will stop" in hint_text

            await pilot.press("enter")
            await pilot.pause()
            assert app.result == 3

    asyncio.run(scenario())


def test_picker_space_toggles_preview_when_empty_and_types_when_filtering() -> None:
    turns = [
        FakeForkTurn(
            turn_no=1,
            model_id="gpt-6",
            user_preview="Setup db",
            reply_preview="Created schema",
            user_text="Setup database migrations",
            reply_text="Created initial schema",
        ),
        FakeForkTurn(
            turn_no=2,
            model_id="gpt-6",
            user_preview="Fix auth token",
            reply_preview="Patched verifier",
            user_text="Fix auth token expiry check\nInclude leeway",
            reply_text="Patched verifier\nAdded regression tests",
            files=({"path": "src/auth.py", "change": "modified"},),
        ),
        FakeForkTurn(
            turn_no=3,
            model_id="gpt-6",
            user_preview="Polish UI",
            reply_preview="Updated layout",
            user_text="Polish status bar layout",
            reply_text="Updated layout",
        ),
    ]
    app = _PickerHostApp(turns)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)

            # Empty filter: space opens expanded preview.
            await pilot.press("space")
            await pilot.pause()
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is True
            assert screen.query_one("#fork-picker-options", Static).display is False
            hint = screen.query_one("#fork-picker-hint", Static).render().plain
            assert "space/esc back" in hint

            # Space returns to list mode and restores focus to filter input.
            await pilot.press("space")
            await pilot.pause()
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is False
            assert screen.query_one("#fork-picker-options", Static).display is True
            assert isinstance(screen.focused, Input)

            # Multi-word search with space must type space into Input, NOT expand.
            for ch in "auth token":
                await pilot.press("space" if ch == " " else ch)
            await pilot.pause()
            search = screen.query_one("#fork-picker-search", Input)
            assert search.value == "auth token"
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is False
            hint = screen.query_one("#fork-picker-hint", Static).render().plain
            assert "tab expand" in hint

            # Filtered cutoff status still reflects total turns (2/3, drops 1).
            status = screen.query_one("#fork-picker-status", Static).render().plain
            assert status == "2/3 · keeps turns 1–2 (drops 1)"

            # Tab opens expanded preview while filter text is present.
            await pilot.press("tab")
            await pilot.pause()
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is True
            body = screen.query_one("#fork-picker-expanded-body", Static).render().plain
            assert "Include leeway" in body
            assert "src/auth.py (modified)" in body

            # Enter from expanded preview forks directly at Turn #2!
            await pilot.press("enter")
            await pilot.pause()
            assert app.result == 2

    asyncio.run(scenario())


def test_picker_esc_and_ctrl_c_back_out_of_expanded_then_cancel() -> None:
    turns = _sample_turns(3)
    app = _PickerHostApp(turns)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)

            # Open expanded preview, press ctrl+c -> back to list (not dismissed).
            await pilot.press("space")
            await pilot.pause()
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is True
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.result == "UNSET"
            assert isinstance(app.screen, ForkPickerScreen)
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is False

            # Open expanded preview again, press escape -> back to list.
            await pilot.press("space")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert app.result == "UNSET"
            assert screen.query_one("#fork-picker-expanded", VerticalScroll).display is False

            # Press ctrl+c in list mode -> dismisses None.
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.result is None

    asyncio.run(scenario())


def test_picker_short_terminal_compresses_preview() -> None:
    turns = _sample_turns(5)
    app = _PickerHostApp(turns)

    async def scenario() -> None:
        async with app.run_test(size=(70, 12)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)
            preview = screen.query_one("#fork-picker-preview", Static).render().plain
            assert len(preview.splitlines()) == 2
            assert preview.splitlines()[0].startswith("You:   ")
            assert preview.splitlines()[1].startswith("Agent: ")
            options = screen.query_one("#fork-picker-options", Static).render().plain
            assert "❯ ✂ #5" in options

    asyncio.run(scenario())


# ---- /fork command & replay integration tests ------------------------------


def test_fork_command_unavailable_when_unpersisted(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )
    app._chat.runtime.list_fork_turns = lambda: (_ for _ in ()).throw(
        SnowError("session_unavailable", "unavailable")
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.execute_command("/fork")
            await pilot.pause()
            assert "Saved sessions are not available here." in transcript(app)

    asyncio.run(scenario())


def test_fork_command_empty_turns_and_bad_arguments(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )
    turns: list[FakeForkTurn] = []
    app._chat.runtime.list_fork_turns = lambda: tuple(turns)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.execute_command("/fork")
            await pilot.pause()
            assert "No completed turns to fork yet." in transcript(app)

            app.execute_command("/fork abc")
            await pilot.pause()
            assert "Usage: /fork [TURN]" in transcript(app)

            turns.extend(_sample_turns(3))
            app.execute_command("/fork 9")
            await pilot.pause()
            assert "Turn 9 out of range (1–3)." in transcript(app)

            app.execute_command("/fork 0")
            await pilot.pause()
            assert "Turn 0 out of range (1–3)." in transcript(app)

    asyncio.run(scenario())


def test_fork_command_blocked_while_turn_running(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnFinished("done", ())]])
    app = make_app(
        tmp_path,
        {first.id: session, second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.submit_message("working")
            await wait_until(lambda: app.turn_running, pilot)
            app._input.set_draft("/fork 1")
            app.execute_command("/fork 1")
            await pilot.pause()
            assert "before you fork sessions" in " ".join(transcript(app).split())
            assert app._input.draft == "/fork 1"
            app._chat.request_stop()
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_fork_fast_path_and_picker_replay_divider_and_note(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )
    sample = _sample_turns(3)
    fork_calls: list[int] = []
    switched_ids: list[str] = []

    def fake_fork_session(turn_no: int) -> str:
        fork_calls.append(turn_no)
        return f"s-forked-{turn_no}"

    def fake_switch(target_id: str, *, config: Any = None, on_done: Any = None) -> SessionInfo:
        switched_ids.append(target_id)
        replayed = tuple(
            ReplayTurn(
                messages=(
                    neutral_user_message(t.user_text),
                    NeutralMessage("assistant", (TextPart(text=t.reply_text),)),
                ),
                files=t.files,
                transcript=None,
            )
            for t in sample[: fork_calls[-1]]
        )
        info = SessionInfo(
            session_id=target_id,
            cwd=app._workspace,
            entry=first,
            thinking=None,
            persisted=True,
            resumed=True,
            turn_count=len(replayed),
            turns=replayed,
            total_turns=len(replayed),
            notes=(),
        )
        if on_done is not None:
            on_done(info)
        return info

    app._chat.runtime.list_fork_turns = lambda: tuple(sample)
    app._chat.runtime.fork_session = fake_fork_session
    app._chat.runtime.request_switch_to_resumed = fake_switch
    app._session_commands.current_session_id = lambda: "s-orig-001"  # type: ignore[method-assign]

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()

            # /fork appears in slash candidates.
            assert any(c["name"] == "/fork" for c in app.slash_candidates())

            # 1) Fast path: /fork 2
            app.execute_command("/fork 2")
            await wait_until(lambda: not app.resetting_viewport, pilot)
            await pilot.pause()
            assert fork_calls == [2]
            assert switched_ids == ["s-forked-2"]
            out = " ".join(transcript(app).split())
            expected_divider = (
                f"forked s-forked-2 from s-orig-001 · turns 1–2 of 3 · {first.id}"
            )
            assert expected_divider in out
            expected_note = (
                "Forked at turn #2. Original session s-orig-001 kept on disk "
                "(/resume s-orig-001 to return). Workspace files on disk were not modified."
            )
            assert expected_note in out

            # History blocks must preserve the fork divider across ctrl+o redraws.
            app._redraw_session_for_detail()
            redrawn = " ".join(transcript(app).split())
            assert expected_divider in redrawn
            assert expected_note in redrawn

            # 2) Interactive picker: /fork -> up -> enter forks at turn #2
            app.execute_command("/fork")
            await pilot.pause()
            assert isinstance(app.screen, ForkPickerScreen)
            await pilot.press("up", "enter")
            await wait_until(lambda: len(fork_calls) == 2 and not app.resetting_viewport, pilot)
            await pilot.pause()
            assert fork_calls == [2, 2]
            assert app.focused is app._input

            # 3) Picker cancelled via ctrl+c (through AgentTuiApp.action_chat_ctrl_c)
            app.execute_command("/fork")
            await pilot.pause()
            assert isinstance(app.screen, ForkPickerScreen)
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not isinstance(app.screen, ForkPickerScreen)
            assert fork_calls == [2, 2]
            assert app.focused is app._input

    asyncio.run(scenario())


def test_picker_pageup_pagedown_in_list_and_expanded_modes() -> None:
    turns = [
        FakeForkTurn(
            turn_no=i,
            model_id="gpt-6",
            user_preview=f"Prompt {i}",
            reply_preview=f"Reply {i}",
            user_text=f"Prompt {i}\n" + "\n".join(f"user line {n}" for n in range(20)),
            reply_text=f"Reply {i}\n" + "\n".join(f"reply line {n}" for n in range(30)),
        )
        for i in range(1, 25)
    ]
    app = _PickerHostApp(turns)

    async def scenario() -> None:
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ForkPickerScreen)
            assert screen._selected == 23

            await pilot.press("pageup")
            await pilot.pause()
            assert screen._selected < 23
            assert isinstance(screen.focused, Input)

            moved_pos = screen._selected
            await pilot.press("pagedown")
            await pilot.pause()
            assert screen._selected > moved_pos

            # Expand and scroll with down / pagedown / up / pageup.
            await pilot.press("space")
            await pilot.pause()
            expanded = screen.query_one("#fork-picker-expanded", VerticalScroll)
            assert expanded.display is True
            await pilot.press("pagedown")
            await pilot.pause()
            assert expanded.scroll_y > 0
            await pilot.press("pageup")
            await pilot.pause()
            assert expanded.scroll_y == 0

    asyncio.run(scenario())


def test_fork_end_to_end_with_real_session_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full persistence round-trip over real ``SessionStore`` + ``AgentRuntime``."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    first, second = make_entries(tmp_path)
    config = _session_config((first, second), tmp_path)
    opened = open_or_resume_session(
        config=config,
        model_id=None,
        cwd=str(ws),
        session_id=None,
        continue_latest=False,
        mode="chat",
    )
    app = make_persist_app(
        tmp_path, (first, second), opened.entry, ws, controller=opened.controller
    )
    try:
        async def scenario() -> None:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                for prompt in ("alpha task", "beta task", "gamma task"):
                    app._input.text = prompt
                    app.submit_message(prompt)
                    await wait_until(lambda: not app.turn_running, pilot)
                orig_id = app._chat.session_id
                assert orig_id is not None

                # Open /fork picker, move up from #3 to #2, press enter.
                app.execute_command("/fork")
                await pilot.pause()
                assert isinstance(app.screen, ForkPickerScreen)
                await pilot.press("up", "enter")
                await wait_until(
                    lambda: app._chat.session_id != orig_id and not app.resetting_viewport,
                    pilot,
                )
                await pilot.pause()

                forked_id = app._chat.session_id
                assert forked_id is not None and forked_id != orig_id
                out = " ".join(transcript(app).split())
                assert f"forked {forked_id} from {orig_id} · turns 1–2 of 3" in out
                assert f"Forked at turn #2. Original session {orig_id} kept on disk" in out
                assert "alpha task" in out
                assert "beta task" in out
                assert "gamma task" not in out.split(f"forked {forked_id}")[-1]

                store = SessionStore()
                assert store.get_session_meta(orig_id).turn_count == 3
                assert store.get_session_meta(forked_id).turn_count == 2

                # Fast-path /fork 1 from the forked session creates a 1-turn branch.
                app.execute_command("/fork 1")
                await wait_until(
                    lambda: app._chat.session_id != forked_id and not app.resetting_viewport,
                    pilot,
                )
                await pilot.pause()
                second_fork_id = app._chat.session_id
                assert second_fork_id not in (orig_id, forked_id)
                assert store.get_session_meta(second_fork_id).turn_count == 1

                # /resume <orig_id> returns cleanly to the 3-turn original session.
                app.execute_command(f"/resume {orig_id}")
                await wait_until(
                    lambda: app._chat.session_id == orig_id and not app.resetting_viewport,
                    pilot,
                )
                await pilot.pause()
                assert app._chat.turn_count == 3

        asyncio.run(scenario())
    finally:
        opened.controller.close()
