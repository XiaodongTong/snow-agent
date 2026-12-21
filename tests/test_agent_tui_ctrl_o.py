"""Tests for Antigravity-style full-session inline ctrl+o expand/collapse."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from _agent_tui_harness import (
    _SGR_RE,
    FakeTuiSession,
    make_app,
    make_entries,
    transcript_lines,
    wait_until,
)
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
from snow_agent.core.agent_session_store import ReplayTurn, SessionStore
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
from snow_agent.entrypoints.agent_tui.history_replay import build_history_blocks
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


def _full_buffer_plain(app: AgentTuiApp) -> str:
    """Combined scrollback + live page text as rendered in the native terminal buffer."""
    scrollback = _SGR_RE.sub("", app.transcript_text)
    page = "\n".join(_page_blocks(app))
    return f"{scrollback}\n{page}" if page else scrollback


def test_ctrl_o_after_long_final_answer_redraws_inline_and_collapses_cleanly(
    tmp_path: Path,
) -> None:
    """After a long answer evicts ActivityGroup to scrollback, ctrl+o redraws the whole
    conversation expanded in native scrollback (no modal!) and collapses back cleanly."""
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

            # Long answer pushed ActivityGroup out of the live page into scrollback.
            assert not any(isinstance(block, ActivityGroup) for block in app._turn_tail._blocks)
            initial = _full_buffer_plain(app)
            assert "Finished · 3 steps" in initial
            assert "inspect auth module carefully" not in initial

            # 1st ctrl+o: stays inline (no modal!), keeps input focus, expands full history.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert app._input.has_focus
            assert app._writer.tool_detail is True
            assert "tool-detail" in str(app.query_one("#status-model", Static).content)

            expanded = _full_buffer_plain(app)
            assert expanded.count("❯ fix auth ttl") == 1
            assert "snow-agent " in expanded
            assert "▾ 3 steps · 1 read · 1 edit · 1 bash" in expanded
            assert "inspect auth module carefully" in expanded
            assert "check token expiry" in expanded
            assert "✓ Read auth.py · 42 B" in expanded
            assert "✓ Edit auth.py · +1 -1" in expanded
            assert "1 - ttl = 10" in expanded and "1 + ttl = 60" in expanded
            assert "✓ Bash pytest -q · exit 0 · 420ms" in expanded
            assert "5 passed" in expanded
            assert "Paragraph 34: detailed explanation line." in expanded

            # 2nd ctrl+o: collapses entire conversation back cleanly with zero duplicates.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert app._writer.tool_detail is False
            assert "tool-detail" not in str(app.query_one("#status-model", Static).content)

            collapsed = _full_buffer_plain(app)
            assert collapsed.count("❯ fix auth ttl") == 1
            assert "Finished · 3 steps" in collapsed
            for marker in ("check token expiry", "✓ Read auth.py", "✓ Edit auth.py", "✓ Bash pytest -q"):
                assert initial.count(marker) == collapsed.count(marker) == 1
            assert "inspect auth module carefully" not in collapsed
            assert "1 - ttl = 10" not in collapsed
            assert "5 passed" not in collapsed
            assert "Paragraph 34: detailed explanation line." in collapsed

            # 3rd ctrl+o: can re-expand again at any time.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "inspect auth module carefully" in _full_buffer_plain(app)

    asyncio.run(scenario())


def test_ctrl_o_large_group_on_page_expands_and_collapses_reversibly_inline(
    tmp_path: Path,
) -> None:
    """When expanding a live ActivityGroup overflows viewport height, ctrl+o redraws
    it expanded in scrollback and a second ctrl+o collapses it back onto the compact page."""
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

            assert any("Finished · 1 step" in block for block in _page_blocks(app))

            # Expand: redraws into native buffer with full thinking and Bash output.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            expanded = _full_buffer_plain(app)
            assert "reasoning step 0" in expanded and "reasoning step 17" in expanded
            assert "test case 0 ok" in expanded and "test case 24 ok" in expanded

            # Collapse: returns cleanly to the compact summary with zero leftover expanded lines.
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            assert "Finished · 1 step" in collapsed
            assert "reasoning step 0" not in collapsed
            assert "test case 0 ok" not in collapsed
            assert any("Finished · 1 step" in block for block in _page_blocks(app))

    asyncio.run(scenario())


def test_ctrl_o_works_in_resumed_session_at_startup_and_via_slash_resume(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Resumed sessions (--continue / --session / /resume) expand and collapse all
    persisted thinking and tool calls directly in the native buffer."""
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
    live_session = FakeTuiSession(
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

            scrollback = "\n".join(transcript_lines(app))
            assert "▸ 2 steps · 1 edit · 1 bash" in scrollback
            assert "check app.py then patch it" not in scrollback

            # 1st ctrl+o: expands the persisted thinking, Edit diff and Bash output inline.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            expanded = _full_buffer_plain(app)
            assert f"resumed {sid}" in expanded
            assert "check app.py then patch it" in expanded
            assert "✓ Edit app.py · +1 -1" in expanded
            assert "1 - a = 1" in expanded and "1 + a = 2" in expanded
            assert "✓ Bash pytest -q · exit 0" in expanded
            assert "2 passed" in expanded

            # 2nd ctrl+o: collapses cleanly back to compact summary.
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            assert "Finished · 2 steps" in collapsed
            assert "check app.py then patch it" in collapsed
            assert "✓ Edit app.py · +1 -1" in collapsed
            assert "✓ Bash pytest -q · exit 0" in collapsed
            assert "2 passed" not in collapsed
            assert "1 - a = 1" not in collapsed

            # Follow-up turn appends to history; ctrl+o toggles both turns together.
            await _submit(app, pilot, "list python files")
            await pilot.press("ctrl+o")
            await pilot.pause()
            both_expanded = _full_buffer_plain(app)
            assert "check app.py then patch it" in both_expanded
            assert "follow-up check" in both_expanded
            assert "✓ Glob *.py · 1 file" in both_expanded
            await pilot.press("ctrl+o")
            await pilot.pause()
            both_collapsed = _full_buffer_plain(app)
            assert "check app.py then patch it" in both_collapsed
            assert "follow-up check" in both_collapsed
            assert "▾ thinking" not in both_collapsed

            # /new leaves prior output in scrollback, outside the scope of ctrl+o.
            app.query_one("#input", TextArea).text = "/new"
            await pilot.press("enter")
            await pilot.pause()
            assert not app._turn_tail.has_expandable_history()
            after_new = _full_buffer_plain(app)
            assert after_new.count("check app.py then patch it") == 1
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert _full_buffer_plain(app) == after_new

            # /resume resets tool_detail and ctrl+o immediately expands the resumed session.
            app.query_one("#input", TextArea).text = f"/resume {sid}"
            await pilot.press("enter")
            await wait_until(lambda: f"resumed {sid}" in "\n".join(transcript_lines(app)), pilot)
            await pilot.pause()
            assert app._writer.tool_detail is False
            await pilot.press("ctrl+o")
            await pilot.pause()
            resumed_expanded = _full_buffer_plain(app)
            assert "check app.py then patch it" in resumed_expanded
            assert "1 + a = 2" in resumed_expanded
            await pilot.press("ctrl+o")
            await pilot.pause()
            resumed_compact = _full_buffer_plain(app)
            assert "check app.py then patch it" in resumed_compact
            assert "1 + a = 2" not in resumed_compact

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()


def test_ctrl_o_survives_plan_card_flush_and_restore_full_after_resize(tmp_path: Path) -> None:
    """Plan-card flush and resize omit_leading_lines keep all history expandable and collapsible."""
    first, second = make_entries(tmp_path)
    channel = InteractionChannel()
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("investigating before asking\nsecond line\n"),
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
    app._chat.runtime._state.binding.tools.interaction = channel
    app._chat.runtime._state.binding.tools.mode = PLAN

    async def scenario() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "plan this")
            app._plan.before_card("AskUserQuestion", {})
            assert app._turn_tail._blocks == []

            await pilot.press("ctrl+o")
            await pilot.pause()
            expanded = _full_buffer_plain(app)
            assert "investigating before asking" in expanded
            assert "✓ Read plan.md · 8 B" in expanded

            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            assert "Finished · 1 step" in collapsed
            assert "investigating before asking" not in collapsed

    asyncio.run(scenario())


def test_restore_full_recovers_lines_after_resize_omissions() -> None:
    """Blocks trimmed by omit_leading_lines restore complete content before redraw."""
    row = ThinkingRow(expanded=True)
    row.lead = True
    row.reel.push("line one\nline two\nline three\n")
    row.omit_leading_lines(2)
    row.restore_full()
    assert row.lead is True
    assert "line one" in row.text and "line three" in row.text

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
    group.restore_full()
    restored = "\n".join(group.lines(80))
    assert "▾ 1 step · 1 read" in restored and "group thought" in restored

    text_block = _Text("✓ check [1/1]\n", "✓ check [1/1]\n  ├─ stdout:\n  │  ok\n")
    text_block.omit_leading_lines(2)
    text_block.restore_full()
    text_block.set_expanded(True, 80)
    assert "✓ check [1/1]" in "\n".join(text_block.lines(80))
    assert "ok" in "\n".join(text_block.lines(80))


def test_build_history_blocks_reconstructs_resumed_turns_with_divider() -> None:
    """Reconstructed replay groups preserve divider, thinking, and Edit diffs."""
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
    blocks = build_history_blocks([turn], divider="resumed s-1 · 1 turns · m", width=90)
    for block in blocks:
        block.set_expanded(True, 90)
    rendered = "".join(block.commit(90) for block in blocks)
    assert "resumed s-1 · 1 turns · m" in rendered
    assert "need to swap old with new" in rendered
    assert "1 - old" in rendered and "1 + new" in rendered
    assert "Swapped." in rendered


def test_ctrl_o_keeps_streaming_thought_and_live_calls_together(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(90, 15)) as pilot:
            await pilot.pause()
            writer = app._writer
            writer.visual_thinking = True
            writer.begin_turn("inspect")
            await writer.show_event(ThinkingDelta("".join(f"step {i:02}\n" for i in range(24))))
            await pilot.press("ctrl+o")
            await writer.show_event(ThinkingDelta("continued thought\n"))
            await pilot.pause()
            text = _full_buffer_plain(app)
            assert text.count("▾ thinking") == 1
            assert text.index("step 00") < text.index("step 23") < text.index("continued thought")
            await writer.show_event(ToolCallStarted("Read", "a", {"file_path": "first.txt"}))
            await writer.show_event(ToolCallStarted("Read", "b", {"file_path": "second.txt"}))
            for key, path in (("b", "second.txt"), ("a", "first.txt")):
                result = {"ok": True, "data": {"path": path, "bytes": 10}}
                await writer.show_event(ToolCallFinished("Read", key, True, result=result))
            await writer.show_event(ThinkingDelta("finished reading"))
            await writer.show_event(TurnFinished("Complete.", ()))
            await pilot.pause()
            for _ in range(2):
                expanded = _full_buffer_plain(app)
                markers = (
                    "❯ inspect", "step 00", "continued thought", "✓ Read first.txt",
                    "✓ Read second.txt", "finished reading", "Complete.",
                )
                assert all(expanded.count(item) == 1 for item in markers)
                indices = [expanded.index(item) for item in markers]
                assert indices == sorted(indices)
                assert "Running" not in expanded and "running…" not in expanded
                assert expanded.count("▾ thinking") == 2
                await pilot.press("ctrl+o")
                collapsed = _full_buffer_plain(app)
                assert collapsed.count("Finished · 2 steps") == 1
                assert "step 00" not in collapsed and "finished reading" in collapsed
                assert collapsed.count("✓ Read first.txt") == collapsed.count("✓ Read second.txt") == 1
                await pilot.press("ctrl+o")

    asyncio.run(scenario())


def test_replay_preserves_interleaved_parts_and_repeated_call_ids() -> None:
    def call(command: str) -> ToolCallPart:
        args = {"command": command}
        return ToolCallPart("same", "Bash", args, json.dumps(args))

    def result(output: str) -> NeutralMessage:
        data = {"ok": True, "data": {"exit_code": 0, "stdout": output}}
        return NeutralMessage("tool", (ToolResultPart("same", "Bash", json.dumps(data)),))

    turn = ReplayTurn(
        messages=(
            neutral_user_message("inspect"),
            NeutralMessage("assistant", (
                ThinkingPart("before first"), call("command-one"),
                ThinkingPart("after first"), TextPart("Interim reply."),
            )),
            result("output-one"),
            NeutralMessage("assistant", (ThinkingPart("before second"), call("command-two"))),
            result("output-two"),
            NeutralMessage("assistant", (TextPart("Final reply."),)),
        ),
        files=(),
        transcript=None,
    )
    blocks = build_history_blocks([turn], width=90)
    for block in blocks:
        block.set_expanded(True, 90)
    rendered = "".join(block.commit(90) for block in blocks)
    markers = (
        "before first", "✓ Bash command-one", "output-one", "after first", "Interim reply.",
        "before second", "✓ Bash command-two", "output-two", "Final reply.",
    )
    assert all(rendered.count(marker) == 1 for marker in markers)
    indices = [rendered.index(marker) for marker in markers]
    assert indices == sorted(indices)


def _read_turn(call_id: str, path: str, line: str, answer: str) -> list[Any]:
    """A turn that thinks, reads one file and answers."""
    return [
        ThinkingDelta(f"look up {path}\n"),
        ToolCallStarted(name="Read", call_id=call_id, arguments={"file_path": path}),
        ToolCallFinished(
            name="Read",
            call_id=call_id,
            ok=True,
            result={"ok": True, "data": {"path": path, "lines": [{"line": 1, "text": line}]}},
        ),
        TextDelta(answer),
        TurnFinished(answer, ()),
    ]


def _assert_once_in_order(text: str, *markers: str) -> None:
    assert all(text.count(marker) == 1 for marker in markers), [
        (marker, text.count(marker)) for marker in markers
    ]
    indices = [text.index(marker) for marker in markers]
    assert indices == sorted(indices), markers


def test_ctrl_o_reveals_the_turns_final_only_hid_once_it_is_switched_off(
    tmp_path: Path,
) -> None:
    """GitHub #23: a turn that ran under ctrl+t prints its user message and
    answer only, yet keeps its thinking and tool calls in the session history.
    ctrl+o shows them like any other turn once ctrl+t is off; while ctrl+t
    stays on they stay hidden, and neither switch reprints or withdraws what
    the scrollback already holds."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            _read_turn("r1", "first.txt", "A17 已寄出 SF804", "First done.\n"),
            _read_turn("r2", "second.txt", "B23 待取件 JD615", "Second done.\n"),
            _read_turn("r3", "third.txt", "C31 已签收", "Third done.\n"),
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await _submit(app, pilot, "one")
            await pilot.press("ctrl+t")
            await _submit(app, pilot, "two")
            hidden = _full_buffer_plain(app)
            _assert_once_in_order(
                hidden, "❯ one", "✓ Read first.txt", "First done.", "❯ two", "Second done."
            )
            for marker in ("second.txt", "look up second", "B23", "JD615"):
                assert marker not in hidden
            # recorded for the session, kept off the page
            tail = app._turn_tail
            concealed = [
                block for block in tail.history_blocks
                if isinstance(block, ActivityGroup) and block.concealed
            ]
            assert len(concealed) == 1 and concealed[0].tool_count == 1
            assert not any(block is concealed[0] for block in tail._blocks)

            # ctrl+o while ctrl+t stays on: the hidden turn stays hidden.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "look up first.txt" in _full_buffer_plain(app)
            assert "second.txt" not in _full_buffer_plain(app)
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "second.txt" not in _full_buffer_plain(app)

            # ctrl+t off changes later output only: nothing is printed or redrawn.
            printed = app.transcript_text
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert app.transcript_text == printed
            assert "final-only" not in str(app.query_one("#status-model", Static).content)
            assert "second.txt" not in _full_buffer_plain(app)

            # ctrl+o: the second turn expands exactly like the first one.
            await pilot.press("ctrl+o")
            await pilot.pause()
            expanded = _full_buffer_plain(app)
            _assert_once_in_order(
                expanded,
                "❯ one", "look up first.txt", "A17 已寄出 SF804", "First done.",
                "❯ two", "look up second.txt", "✓ Read second.txt · 1 line",
                "├─ path: second.txt", "B23 待取件 JD615", "Second done.",
            )
            assert expanded.count("╰─ 1 line") == 2

            # ctrl+o again: it collapses into the same compact group as turn one.
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            assert collapsed.count("Finished · 1 step") == 2
            _assert_once_in_order(
                collapsed, "❯ one", "✓ Read first.txt", "First done.",
                "❯ two", "✓ Read second.txt · 1 line", "Second done.",
            )
            assert "B23 待取件 JD615" not in collapsed
            assert "path: second.txt" not in collapsed

            # ctrl+t on again: the rows already in the scrollback stay, once.
            printed = app.transcript_text
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert app.transcript_text == printed
            await pilot.press("ctrl+o")
            await pilot.pause()
            revealed = _full_buffer_plain(app)
            _assert_once_in_order(
                revealed, "✓ Read first.txt", "✓ Read second.txt · 1 line", "B23 待取件 JD615"
            )
            await pilot.press("ctrl+o")
            await pilot.pause()

            # A later turn under ctrl+t is hidden again until the next reveal.
            await _submit(app, pilot, "three")
            later = _full_buffer_plain(app)
            _assert_once_in_order(later, "❯ three", "Third done.")
            assert "third.txt" not in later
            await pilot.press("ctrl+t")
            await pilot.press("ctrl+o")
            await pilot.pause()
            _assert_once_in_order(
                _full_buffer_plain(app), "✓ Read third.txt · 1 line", "C31 已签收", "Third done."
            )

    asyncio.run(scenario())


def test_ctrl_t_mid_turn_keeps_what_is_visible_and_hides_the_rest_until_revealed(
    tmp_path: Path,
) -> None:
    """ctrl+t inside a running turn: the open thinking row and the in-flight
    call stay and settle where they are; the activity after the switch is
    recorded concealed. ctrl+o shows the whole run once ctrl+t is off."""
    first, second = make_entries(tmp_path)
    gate = asyncio.Event()

    def result(path: str, line: str) -> dict[str, Any]:
        return {"ok": True, "data": {"path": path, "lines": [{"line": 1, "text": line}]}}

    session = FakeTuiSession(
        first,
        [[
            ThinkingDelta("first thought\n"),
            ToolCallStarted("Read", "a", {"file_path": "a.txt"}),
            ThinkingDelta("second thought\n"),
            gate,
            ToolCallFinished("Read", "a", True, result=result("a.txt", "shown before the switch")),
            ThinkingDelta("hidden thought\n"),
            ToolCallStarted("Read", "c", {"file_path": "c.txt"}),
            ToolCallFinished("Read", "c", True, result=result("c.txt", "started after the switch")),
            TextDelta("Done.\n"),
            TurnFinished("Done.\n", ()),
        ]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "inspect"
            await pilot.press("enter")
            await wait_until(lambda: "second thought" in "\n".join(_page_blocks(app)), pilot)
            await pilot.press("ctrl+t")
            gate.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            shown = _full_buffer_plain(app)
            _assert_once_in_order(
                shown, "❯ inspect", "second thought", "✓ Read a.txt · 1 line", "Done."
            )
            for marker in ("hidden thought", "Read c.txt", "started after the switch"):
                assert marker not in shown

            await pilot.press("ctrl+t")
            await pilot.press("ctrl+o")
            await pilot.pause()
            # A tool row sits where the call started: the thought that arrived
            # while it was running follows it.
            _assert_once_in_order(
                _full_buffer_plain(app),
                "❯ inspect", "first thought", "✓ Read a.txt · 1 line",
                "shown before the switch", "second thought", "hidden thought",
                "✓ Read c.txt · 1 line", "started after the switch", "Done.",
            )
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            assert collapsed.count("Finished · 1 step") == 2
            _assert_once_in_order(
                collapsed, "✓ Read a.txt · 1 line", "✓ Read c.txt · 1 line", "Done."
            )

    asyncio.run(scenario())


def test_final_only_keeps_cut_short_rows_and_reveals_the_rest_without_duplicates(
    tmp_path: Path,
) -> None:
    """What ctrl+t cut short still prints on its own; the calls that reported a
    result stay out of the transcript until ctrl+t is off, and appear once."""
    first, second = make_entries(tmp_path)

    def result(path: str, line: str) -> dict[str, Any]:
        return {"ok": True, "data": {"path": path, "lines": [{"line": 1, "text": line}]}}

    session = FakeTuiSession(
        first,
        [[
            ToolCallStarted("Read", "r1", {"file_path": "ok.py"}),
            ToolCallFinished("Read", "r1", True, result=result("ok.py", "read before the timeout")),
            ToolCallStarted("Bash", "b1", {"command": "sleep 1000"}),
            ToolCallFinished(
                "Bash", "b1", True,
                result={
                    "ok": True,
                    "data": {"exit_code": -15, "stdout": "", "stderr": "", "timed_out": True},
                },
            ),
            ToolCallStarted("Read", "r2", {"file_path": "after.py"}),
            ToolCallFinished(
                "Read", "r2", True, result=result("after.py", "read after the timeout")
            ),
            TextDelta("Could not complete cleanly.\n"),
            TurnFinished("Could not complete cleanly.\n", ()),
        ]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            await pilot.press("ctrl+t")
            await _submit(app, pilot, "edit and test")
            shown = _full_buffer_plain(app)
            _assert_once_in_order(
                shown, "❯ edit and test", "⊘ Bash sleep 1000 · timed out",
                "Could not complete cleanly.",
            )
            for marker in ("Read ok.py", "Read after.py", "read before", "read after"):
                assert marker not in shown

            # ctrl+o under ctrl+t expands the cut-short row alone.
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "⊘ Bash sleep 1000 · timed out" in _full_buffer_plain(app)
            assert "Read ok.py" not in _full_buffer_plain(app)
            await pilot.press("ctrl+o")
            await pilot.press("ctrl+t")
            await pilot.press("ctrl+o")
            await pilot.pause()
            _assert_once_in_order(
                _full_buffer_plain(app),
                "✓ Read ok.py · 1 line", "read before the timeout",
                "⊘ Bash sleep 1000 · timed out",
                "✓ Read after.py · 1 line", "read after the timeout", "Could not complete cleanly.",
            )

    asyncio.run(scenario())


def test_ctrl_o_reveals_a_final_only_turn_the_same_way_after_resume(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A turn saved under ctrl+t replays as it printed, without its process;
    ctrl+o rebuilds the process from the saved messages like it does live."""
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first, second = make_entries(tmp_path)
    store = SessionStore()
    sid = "s-" + "b" * 16
    read_args = {"file_path": "second.txt"}
    store.commit_turn(
        session_id=sid,
        cwd=str(workspace.resolve()),
        model_id=first.id,
        thinking=None,
        user_text="read second.txt",
        reply="B23 is waiting for pickup, waybill JD615.",
        files=[],
        delta_messages=[
            neutral_user_message("read second.txt"),
            NeutralMessage(
                "assistant",
                (
                    ThinkingPart("look up second.txt"),
                    ToolCallPart("c1", "Read", read_args, json.dumps(read_args)),
                ),
            ),
            NeutralMessage(
                "tool",
                (
                    ToolResultPart(
                        "c1",
                        "Read",
                        json.dumps(
                            {
                                "ok": True,
                                "data": {
                                    "path": "second.txt",
                                    "lines": [{"line": 1, "text": "B23 待取件 JD615"}],
                                },
                            }
                        ),
                    ),
                ),
            ),
            NeutralMessage("assistant", (TextPart("B23 is waiting for pickup, waybill JD615."),)),
        ],
        # what the live chat printed under ctrl+t
        transcript=(
            "\n❯ read second.txt\n\nB23 is waiting for pickup, waybill JD615.\n"
            "\n\x1b[90mTotal time: 12s\x1b[0m\n"
        ),
    )
    cfg = ModelsConfig(
        entries=(first, second), default_id=first.id, config_path=tmp_path / "models.yaml"
    )
    opened = open_or_resume_session(
        config=cfg,
        model_id=None,
        cwd=str(workspace),
        session_id=sid,
        continue_latest=False,
        mode="chat",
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
        session_factory=lambda *_a, **_kw: FakeTuiSession(first, []),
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
            replayed = "\n".join(transcript_lines(app))
            assert "❯ read second.txt" in replayed
            assert "B23 is waiting for pickup, waybill JD615." in replayed
            assert replayed.count("Total time: 12s") == 1
            assert "Read second.txt" not in replayed and "look up second.txt" not in replayed

            await pilot.press("ctrl+o")
            await pilot.pause()
            _assert_once_in_order(
                _full_buffer_plain(app),
                "❯ read second.txt", "look up second.txt", "✓ Read second.txt · 1 line",
                "B23 待取件 JD615", "B23 is waiting for pickup, waybill JD615.",
                "Total time: 12s",
            )
            await pilot.press("ctrl+o")
            await pilot.pause()
            collapsed = _full_buffer_plain(app)
            _assert_once_in_order(
                collapsed, "❯ read second.txt", "Finished · 1 step", "✓ Read second.txt · 1 line",
                "B23 is waiting for pickup, waybill JD615.",
                "Total time: 12s",
            )
            assert "B23 待取件 JD615" not in collapsed

    try:
        asyncio.run(scenario())
    finally:
        opened.controller.close()
