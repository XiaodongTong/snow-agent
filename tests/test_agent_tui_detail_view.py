"""Tests for always-accessible ctrl+o expanded thinking and tool details."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from _agent_tui_harness import (
    FakeTuiSession,
    make_app,
    make_entries,
    transcript_lines,
    wait_until,
)
from textual.containers import VerticalScroll
from textual.widgets import Static, TextArea

from snow_agent.core.agent_events import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelsConfig
from snow_agent.core.agent_plan import PLAN, InteractionChannel
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_sessions import open_or_resume_session
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.entrypoints.agent_tui.activity_group import ActivityGroup
from snow_agent.entrypoints.agent_tui.chat_app import AgentTuiApp
from snow_agent.entrypoints.agent_tui.detail_view import (
    TranscriptDetailScreen,
    build_history_blocks,
    render_detail_document,
)
from snow_agent.entrypoints.agent_tui.thinking_row import ThinkingRow
from snow_agent.entrypoints.agent_tui.turn_tail import _Text


async def _submit(app: AgentTuiApp, pilot: Any, text: str) -> None:
    app.query_one("#input", TextArea).text = text
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)
    await pilot.pause()


def _page_blocks(app: AgentTuiApp) -> list[str]:
    tail = app._turn_tail
    width = tail._width()
    return ["\n".join(block.lines(width)) for block in tail._blocks]


def _detail_plain(app: AgentTuiApp) -> str:
    assert isinstance(app.screen, TranscriptDetailScreen)
    body = app.screen.query_one("#detail-body", Static)
    content = body.content
    return content.plain if hasattr(content, "plain") else str(content)


def test_ctrl_o_after_long_final_answer_opens_scrollable_details_and_collapses_cleanly(
    tmp_path: Path,
) -> None:
    """After a long answer evicts the ActivityGroup to scrollback, ctrl+o still
    opens full thinking and tool details at any time and collapses right back."""
    first, second = make_entries(tmp_path)
    long_answer = "\n\n".join(f"Paragraph {i}: detailed explanation line." for i in range(35)) + "\n"
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("inspect auth module carefully\ncheck token expiry\n"),
                ToolCallStarted(name="Read", call_id="r1", arguments={"file_path": "auth.py"}),
                ToolCallFinished(
                    name="Read",
                    call_id="r1",
                    ok=True,
                    result={"ok": True, "data": {"path": "auth.py", "bytes": 42}},
                ),
                ToolCallStarted(
                    name="Edit",
                    call_id="e1",
                    arguments={
                        "file_path": "auth.py",
                        "old_string": "ttl = 10\n",
                        "new_string": "ttl = 60\n",
                    },
                ),
                ToolCallFinished(
                    name="Edit",
                    call_id="e1",
                    ok=True,
                    result={"ok": True, "data": {"path": "auth.py", "change": "modified"}},
                ),
                ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest -q"}),
                ToolCallFinished(
                    name="Bash",
                    call_id="b1",
                    ok=True,
                    duration_ms=420,
                    result={"ok": True, "data": {"exit_code": 0, "stdout": "5 passed\n", "stderr": ""}},
                ),
                TextDelta(long_answer),
                TurnFinished(long_answer, (FileChange("auth.py", "modified"),)),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "fix auth ttl")

            # The long answer evicted the ActivityGroup from the live page.
            assert not any(isinstance(block, ActivityGroup) for block in app._turn_tail._blocks)
            before_scrollback = list(app._transcript_chunks)

            # First ctrl+o opens TranscriptDetailScreen with full thinking & tool details.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            detail = _detail_plain(app)
            assert "❯ fix auth ttl" in detail
            assert "inspect auth module carefully" in detail
            assert "check token expiry" in detail
            assert "✓ Read auth.py · 42 B" in detail
            assert "✓ Edit auth.py · +1 -1" in detail
            assert "1 - ttl = 10" in detail and "1 + ttl = 60" in detail
            assert "✓ Bash pytest -q · exit 0 · 420ms" in detail
            assert "5 passed" in detail
            # Initial scroll targets the expanded ActivityGroup rather than hiding it above the long answer.
            scroll = app.screen.query_one("#detail-scroll", VerticalScroll)
            assert scroll.scroll_offset.y <= app.screen._group_offsets[-1]

            # Pressing ctrl+o again collapses cleanly back to the chat with no scrollback spam.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)
            assert app.screen_stack[-1] is app.screen_stack[0]
            assert app._transcript_chunks == before_scrollback

            # Re-opening at any later time works, and ctrl+c closes the modal without quitting.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)
            assert not app._exit_window_open

    asyncio.run(scenario())


def test_ctrl_o_large_group_on_page_opens_detail_viewer_instead_of_irreversible_eviction(
    tmp_path: Path,
) -> None:
    """When expanding a live ActivityGroup would overflow the page budget and evict it
    into scrollback, ctrl+o opens the detail viewer so collapsing keeps the compact page intact."""
    first, second = make_entries(tmp_path)
    long_stdout = "".join(f"test case {i} ok\n" for i in range(25))
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("\n".join(f"reasoning step {i}" for i in range(18)) + "\n"),
                ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest -vv"}),
                ToolCallFinished(
                    name="Bash",
                    call_id="b1",
                    ok=True,
                    duration_ms=300,
                    result={"ok": True, "data": {"exit_code": 0, "stdout": long_stdout, "stderr": ""}},
                ),
                TextDelta("All tests pass.\n"),
                TurnFinished("All tests pass.\n", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "run verbose tests")

            # Collapsed group fits easily on the live page.
            compact_before = _page_blocks(app)
            assert any("▸ 1 step · 1 bash" in block for block in compact_before)
            scrollback_before = list(app._transcript_chunks)

            # Expanded group exceeds the 20-row viewport, so ctrl+o opens the detail viewer.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            detail = _detail_plain(app)
            assert "reasoning step 0" in detail and "reasoning step 17" in detail
            assert "test case 0 ok" in detail and "test case 24 ok" in detail

            # Closing with esc returns to the untouched compact page; nothing was evicted.
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)
            assert _page_blocks(app) == compact_before
            assert app._transcript_chunks == scrollback_before

    asyncio.run(scenario())


def test_ctrl_o_works_in_resumed_session_at_startup_and_via_slash_resume(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Resuming a saved session (--continue / --session / /resume) makes every turn's
    thinking traces and tool details expandable via ctrl+o even when saved collapsed."""
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first, second = make_entries(tmp_path)
    store = SessionStore()
    sid = "s-" + "a" * 16
    edit_args = {"file_path": "app.py", "old_string": "a = 1\n", "new_string": "a = 2\n"}
    bash_args = {"command": "pytest -q"}
    store.commit_turn(
        session_id=sid,
        cwd=str(workspace.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="fix app.py",
        reply="Updated app.py and tests pass.",
        files=[{"path": "app.py", "change": "modified"}],
        delta_messages=[
            neutral_user_message("fix app.py"),
            NeutralMessage(
                "assistant",
                (
                    ThinkingPart("check app.py then patch it"),
                    ToolCallPart("c1", "Edit", edit_args, json.dumps(edit_args)),
                    ToolCallPart("c2", "Bash", bash_args, json.dumps(bash_args)),
                ),
            ),
            NeutralMessage(
                "tool",
                (
                    ToolResultPart(
                        "c1", "Edit", json.dumps({"ok": True, "data": {"path": "app.py", "change": "modified"}})
                    ),
                    ToolResultPart(
                        "c2",
                        "Bash",
                        json.dumps({"ok": True, "data": {"exit_code": 0, "stdout": "2 passed\n", "stderr": ""}}),
                    ),
                ),
            ),
            NeutralMessage("assistant", (TextPart("Updated app.py and tests pass."),)),
        ],
        # Saved transcript only kept the collapsed 2-line summary.
        transcript=(
            "\n❯ fix app.py\n\n▸ 2 steps · 1 edit · 1 bash\n"
            "  ╰─ app.py (+1 -1) · pytest -q (exit 0)\n\nUpdated app.py and tests pass.\n"
        ),
    )

    cfg = ModelsConfig(entries=(first, second), default_id=first.id, config_path=tmp_path / "models.yaml")
    opened = open_or_resume_session(
        config=cfg,
        model_id=None,
        cwd=str(workspace),
        session_id=sid,
        continue_latest=False,
        mode="chat",
    )

    class _FollowUpSession(FakeTuiSession):
        pass

    live_session = _FollowUpSession(
        first,
        [
            [
                ThinkingDelta("follow-up check\n"),
                ToolCallStarted(name="Glob", call_id="g1", arguments={"pattern": "*.py"}),
                ToolCallFinished(
                    name="Glob", call_id="g1", ok=True, result={"ok": True, "data": {"paths": ["app.py"]}}
                ),
                TextDelta("Found app.py.\n"),
                TurnFinished("Found app.py.\n", ()),
            ]
        ],
    )
    tools = type(
        "StubTools",
        (),
        {"root": workspace.resolve(), "definitions": lambda self: ()},
    )()

    app = AgentTuiApp(
        entries=(first, second),
        entry=opened.entry,
        tools=tools,
        workspace=workspace,
        session_factory=lambda *_a, **_kw: live_session,
        config_path=cfg.config_path,
        persistence=opened.controller,
        initial_history=opened.messages,
        initial_turns=opened.turns,
        total_turns=opened.total_turns,
        default_model_id=first.id,
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True

            # Resumed scrollback shows the collapsed summary, not the expanded diff or thinking.
            scrollback = "\n".join(transcript_lines(app))
            assert "▸ 2 steps · 1 edit · 1 bash" in scrollback
            assert "check app.py then patch it" not in scrollback

            # Pressing ctrl+o right after resume expands the persisted thinking, Edit diff and Bash output.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            detail = _detail_plain(app)
            assert "check app.py then patch it" in detail
            assert "✓ Edit app.py · +1 -1" in detail
            assert "1 - a = 1" in detail and "1 + a = 2" in detail
            assert "✓ Bash pytest -q · exit 0" in detail
            assert "2 passed" in detail
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)

            # A new turn appends to the resumed detail history.
            await _submit(app, pilot, "list python files")
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            combined = _detail_plain(app)
            assert "check app.py then patch it" in combined
            assert "follow-up check" in combined
            assert "✓ Glob *.py · 1 file" in combined
            await pilot.press("escape")
            await pilot.pause()

            # /new clears the detail history so old session details do not leak.
            app.query_one("#input", TextArea).text = "/new"
            await pilot.press("enter")
            await pilot.pause()
            assert not app._turn_tail.has_expandable_history()
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)
            assert app._writer.tool_detail is True

            # /resume switches back, resets tool_detail, and ctrl+o immediately opens the resumed details.
            app.query_one("#input", TextArea).text = f"/resume {sid}"
            await pilot.press("enter")
            await wait_until(lambda: f"resumed {sid}" in "\n".join(transcript_lines(app)), pilot)
            await pilot.pause()
            assert app._writer.tool_detail is False
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            assert "check app.py then patch it" in _detail_plain(app)
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_ctrl_o_multi_turn_group_jump_and_live_updates(tmp_path: Path) -> None:
    """Multi-turn sessions support [/] jumping across earlier groups and live updates while open."""
    first, second = make_entries(tmp_path)
    gate = asyncio.Event()

    class MultiSession(FakeTuiSession):
        def __init__(self, entry: Any) -> None:
            super().__init__(entry, [])
            self._call = 0

        async def run_turn(self, text: str, api_key: str):
            self._call += 1
            if self._call == 1:
                yield ThinkingDelta("turn one reasoning\n")
                yield ToolCallStarted(name="Read", call_id="r1", arguments={"file_path": "one.py"})
                yield ToolCallFinished(
                    name="Read", call_id="r1", ok=True, result={"ok": True, "data": {"path": "one.py", "bytes": 5}}
                )
                body = "\n\n".join(f"turn one paragraph {i}" for i in range(25)) + "\n"
                yield TextDelta(body)
                yield TurnFinished(body, ())
                return
            yield ThinkingDelta("turn two live thought\n")
            yield ToolCallStarted(name="Bash", call_id="b2", arguments={"command": "echo live"})
            await gate.wait()
            yield ToolCallFinished(
                name="Bash",
                call_id="b2",
                ok=True,
                duration_ms=150,
                result={"ok": True, "data": {"exit_code": 0, "stdout": "live-done\n", "stderr": ""}},
            )
            yield TextDelta("Turn two finished.\n")
            yield TurnFinished("Turn two finished.\n", ())

    app = make_app(tmp_path, {first.id: MultiSession(first)}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 22)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "first task")

            # Start turn two and open ctrl+o while it is still running.
            app.query_one("#input", TextArea).text = "second task"
            await pilot.press("enter")
            await wait_until(lambda: app._chat.current_tool == "Bash", pilot)

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            title = str(app.screen.query_one("#detail-title", Static).content)
            assert "running" in title
            assert "turn one reasoning" in _detail_plain(app)
            assert "turn two live thought" in _detail_plain(app)
            assert len(app.screen._group_offsets) == 2

            # Jump back to turn one's group with '[', then forward with ']'.
            scroll = app.screen.query_one("#detail-scroll", VerticalScroll)
            await pilot.press("left_square_bracket")
            await pilot.pause()
            y_first = scroll.scroll_offset.y
            await pilot.press("right_square_bracket")
            await pilot.pause()
            assert scroll.scroll_offset.y > y_first

            # Release turn two while the detail screen stays open; it updates live.
            gate.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await wait_until(lambda: "live-done" in _detail_plain(app), pilot)
            assert "Turn two finished." in _detail_plain(app)

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)

    asyncio.run(scenario())


def test_ctrl_o_survives_plan_card_flush(tmp_path: Path) -> None:
    """Flushing TurnTail before a Plan-mode card keeps earlier thinking/tools expandable."""
    first, second = make_entries(tmp_path)
    channel = InteractionChannel()
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("investigating before asking\n"),
                ToolCallStarted(name="Read", call_id="r1", arguments={"file_path": "plan.md"}),
                ToolCallFinished(
                    name="Read", call_id="r1", ok=True, result={"ok": True, "data": {"path": "plan.md", "bytes": 8}}
                ),
                TextDelta("Ready to plan.\n"),
                TurnFinished("Ready to plan.\n", ()),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)
    app._tools.interaction = channel
    app._tools.mode = PLAN

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "plan this")
            # Simulate before_card flush that AskUserQuestion / SubmitPlan executes.
            app._plan.before_card("AskUserQuestion", {})
            assert app._turn_tail._blocks == []

            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, TranscriptDetailScreen)
            detail = _detail_plain(app)
            assert "investigating before asking" in detail
            assert "✓ Read plan.md · 8 B" in detail
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert not isinstance(app.screen, TranscriptDetailScreen)

    asyncio.run(scenario())


def test_expanded_rich_lines_ignore_resize_omissions() -> None:
    """Blocks trimmed by omit_leading_lines during resize still render complete details."""
    row = ThinkingRow(expanded=True)
    row.lead = True
    row.reel.push("line one\nline two\nline three\n")
    row.omit_leading_lines(2)
    expanded = [line.plain for line in row.expanded_rich_lines(80)]
    assert "  │ line one" in expanded and "  │ line three" in expanded

    group = ActivityGroup(expanded=True)
    group.lead = True
    t = group.ensure_open_thinking()
    t.reel.push("group thought\n")
    group.start_tool("c1", "◌ Read a.py …\n", "◌ Read a.py …\n", {"name": "Read"})
    group.finish_tool(
        "c1",
        "✓ Read a.py · 1 line\n",
        "✓ Read a.py · 1 line\n  ╰─ 1 line\n",
        {"name": "Read", "ok": True, "envelope": {"ok": True, "data": {"path": "a.py"}}},
    )
    group.settle()
    group.omit_leading_lines(3)
    group_expanded = "\n".join(line.plain for line in group.expanded_rich_lines(80))
    assert "▾ 1 step · 1 read" in group_expanded
    assert "group thought" in group_expanded
    assert "✓ Read a.py · 1 line" in group_expanded

    text_block = _Text("✓ check [1/1]\n", "✓ check [1/1]\n  ├─ stdout:\n  │  ok\n")
    text_block.omit_leading_lines(2)
    doc, offsets, exp_count, step_count = render_detail_document([text_block], width=80)
    assert "✓ check [1/1]" in doc.plain and "ok" in doc.plain
    assert offsets == [0] and exp_count == 1 and step_count == 1


def test_build_history_blocks_reconstructs_resumed_turns_without_fake_duration() -> None:
    """Reconstructed replay groups include thinking and tool diffs with zero wall-clock noise."""
    from snow_agent.core.agent_session_store import ReplayTurn

    args = {"file_path": "x.py", "old_string": "old\n", "new_string": "new\n"}
    turn = ReplayTurn(
        messages=(
            neutral_user_message("update x"),
            NeutralMessage(
                "assistant",
                (
                    ThinkingPart("need to swap old with new"),
                    ToolCallPart("c1", "Edit", args, json.dumps(args)),
                ),
            ),
            NeutralMessage(
                "tool",
                (ToolResultPart("c1", "Edit", json.dumps({"ok": True, "data": {"path": "x.py", "change": "modified"}})),),
            ),
            NeutralMessage("assistant", (TextPart("Swapped."),)),
        ),
        files=({"path": "x.py", "change": "modified"},),
        transcript=None,
    )
    blocks = build_history_blocks([turn], width=90)
    doc, offsets, exp_count, step_count = render_detail_document(blocks, width=90)
    assert "need to swap old with new" in doc.plain
    assert "1 - old" in doc.plain and "1 + new" in doc.plain
    assert "Swapped." in doc.plain
    assert len(offsets) == 1 and exp_count == 1 and step_count == 1
