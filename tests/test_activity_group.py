"""Unit and integrated tests for the Option 4 ActivityGroup presentation."""

from __future__ import annotations

import asyncio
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
from textual.widgets import TextArea

from snow_agent.core.agent_loop import (
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnFinished,
)
from snow_agent.core.agent_inbox import InboxItem
from snow_agent.core.agent_tools import FileChange
from snow_agent.entrypoints.agent_tui.activity_group import ActivityGroup
from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette
from snow_agent.entrypoints.agent_tui.status import SPINNER_FRAMES


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _page_blocks(app: Any) -> list[str]:
    tail = app._turn_tail
    width = tail._width()
    return ["\n".join(block.lines(width)) for block in tail._blocks]


def test_activity_group_live_window_caps_rows_and_settles_to_summary() -> None:
    """Running tools stay inside a bounded 3-row sliding window and fold on settle."""
    clock = _FakeClock()
    group = ActivityGroup(palette=default_transcript_palette(), clock=clock)

    row = group.ensure_open_thinking()
    row.reel.push("inspecting render modules\n")
    group.close_thinking()

    for idx in range(5):
        cid = f"c{idx}"
        name = "Glob" if idx < 2 else "Read"
        group.start_tool(cid, f"◌ {name} file{idx}.py …\n", f"◌ {name} file{idx}.py …\n", {"name": name})
        clock.now += 0.2
        if idx < 4:
            group.finish_tool(
                cid,
                f"✓ {name} file{idx}.py · ok\n",
                f"✓ {name} file{idx}.py · ok\n  ╰─ ok\n",
                {"name": name, "ok": True, "envelope": {"ok": True, "data": {}}},
            )

    live_lines = group.lines(90)
    assert live_lines[0].startswith("▾ ")
    assert "Running · 5 steps · 1.0s" in live_lines[0]
    assert "inspecting render modules" in live_lines[0]
    assert live_lines[1] == "  │ … 2 earlier (2 search)"
    assert live_lines[2] == "  │ ✓ Read file2.py · ok"
    assert live_lines[3] == "  │ ✓ Read file3.py · ok"
    frame = live_lines[0].split()[1]
    assert frame in SPINNER_FRAMES
    assert live_lines[4] == f"  │ {frame} Read file4.py …"
    assert len(live_lines) == 5
    assert group.needs_clock() is True

    # Finishing the last tool stops the spinner clock; settling folds pure read/search to 1 line.
    clock.now += 0.3
    group.finish_tool(
        "c4",
        "✓ Read file4.py · ok\n",
        "✓ Read file4.py · ok\n  ╰─ ok\n",
        {"name": "Read", "ok": True, "envelope": {"ok": True, "data": {}}},
    )
    assert group.needs_clock() is False
    group.settle()
    settled_lines = group.lines(90)
    assert settled_lines == ["▸ 5 steps · 2 search · 3 read · 1.3s  (ctrl+o)"]

    # Committed scrollback omits the interactive (ctrl+o) hint.
    committed = group.commit(90)
    plain_committed = _SGR_RE.sub("", committed)
    assert "(ctrl+o)" not in plain_committed
    assert "5 steps · 2 search · 3 read · 1.3s" in plain_committed


def test_running_rows_animate_together_and_preserve_styled_text() -> None:
    clock = _FakeClock()
    group = ActivityGroup(clock=clock)
    for name in ("Read", "Glob"):
        head = f"\x1b[36m◌ \x1b[0m{name} ◌.py …\n"
        group.start_tool(name, head, head + "  ╰─ running…\n", {"name": name})

    first = group.lines(80)
    assert first[1:] == ["  │ ⠋ Read ◌.py …", "  │ ⠋ Glob ◌.py …"]
    group.set_expanded(True, 80)
    clock.now += 0.15
    expanded = group.rich_lines(80)
    assert [line.plain for line in expanded[1:]] == [
        "  │ ⠙ Read ◌.py …", "  │   ╰─ running…",
        "  │ ⠙ Glob ◌.py …", "  │   ╰─ running…",
    ]
    assert any(span.start <= 4 < span.end and span.style.color for span in expanded[1].spans)
    assert "◌ Read ◌.py …" in group.commit(80)
    group.finish_tool("Glob", "✓ Glob ok", "✓ Glob ok", {"name": "Glob"})
    clock.now += 0.15
    assert group.lines(80)[1:] == ["  │ ⠹ Read ◌.py …", "  │   ╰─ running…", "  │ ✓ Glob ok"]


def test_activity_group_highlight_anchor_aggregates_edits_and_surfaces_warnings() -> None:
    """Multiple edits to one file merge diff counts; colliding basenames disambiguate;
    interrupted or backgrounded Bash calls stay visible on the highlight anchor."""
    clock = _FakeClock()
    group = ActivityGroup(palette=None, clock=clock)

    edits = [
        ("e1", "src/a/render.py", "a = 1\n", "a = 2\nb = 3\n"),
        ("e2", "src/a/render.py", "b = 3\n", "b = 4\nc = 5\n"),
        ("e3", "src/b/render.py", "x = 1\n", "x = 2\n"),
    ]
    for cid, path, old_s, new_s in edits:
        args = {"file_path": path, "old_string": old_s, "new_string": new_s}
        group.start_tool(cid, f"◌ Edit {path} …\n", f"◌ Edit {path} …\n", {"name": "Edit", "arguments": args})
        group.finish_tool(
            cid,
            f"✓ Edit {path} · modified\n",
            f"✓ Edit {path} · modified\n",
            {
                "name": "Edit",
                "arguments": args,
                "ok": True,
                "envelope": {"ok": True, "data": {"path": path, "change": "modified"}},
            },
        )

    group.start_tool("b1", "◌ Bash sleep 60 …\n", "◌ Bash sleep 60 …\n", {"name": "Bash", "arguments": {"command": "sleep 60"}})
    group.finish_tool(
        "b1",
        "⊘ Bash sleep 60 · timed out\n",
        "⊘ Bash sleep 60 · timed out\n",
        {
            "name": "Bash",
            "arguments": {"command": "sleep 60"},
            "ok": True,
            "envelope": {"ok": True, "data": {"timed_out": True, "exit_code": -15}},
        },
    )
    group.settle()

    lines = group.lines(110)
    assert len(lines) == 2
    assert lines[0] == "▸ 4 steps · 3 edit · 1 bash  (ctrl+o)"
    # Warning/interrupted item is prioritized first; same-path edits are summed (+4 -2);
    # colliding basenames keep their distinguishing parent directory.
    assert lines[1] == "  ╰─ sleep 60 (timed out) · a/render.py (+4 -2) · b/render.py (+1 -1)"

    # Narrow width truncates gracefully with +N more while keeping priority warning visible.
    narrow = group.lines(44)
    assert len(narrow) == 2
    assert narrow[1].startswith("  ╰─ sleep 60 (timed out)")
    assert "+2 more" in narrow[1] or "+1 more" in narrow[1]


def test_activity_group_expanded_mode_and_omit_leading_lines() -> None:
    """Expanded mode renders thinking segments without double rails alongside tool details,
    and omit_leading_lines trims scrolled-off top rows cleanly."""
    group = ActivityGroup(expanded=True, palette=None)
    group.lead = True
    row = group.ensure_open_thinking()
    row.reel.push("first thought\nsecond thought\n")
    group.start_tool("c1", "◌ Read a.py …\n", "◌ Read a.py …\n", {"name": "Read", "arguments": {"file_path": "a.py"}})
    group.finish_tool(
        "c1",
        "✓ Read a.py · 2 lines\n",
        "✓ Read a.py · 2 lines\n  ├─ path: a.py\n  ╰─ 2 lines\n",
        {"name": "Read", "ok": True, "envelope": {"ok": True, "data": {"path": "a.py"}}},
    )
    group.settle()

    assert group.lines(80) == [
        "",
        "▾ 1 step · 1 read",
        "  │ ▾ thinking",
        "  │   first thought",
        "  │   second thought",
        "  │ ✓ Read a.py · 2 lines",
        "  │   ├─ path: a.py",
        "  │   ╰─ 2 lines",
    ]
    assert group.omit_leading_lines(3) is False
    assert group.lines(80) == [
        "  │   first thought",
        "  │   second thought",
        "  │ ✓ Read a.py · 2 lines",
        "  │   ├─ path: a.py",
        "  │   ╰─ 2 lines",
    ]
    assert group.omit_leading_lines(10) is True
    assert group.lines(80) == []


def test_integrated_multi_step_turn_groups_interleaved_thinking_and_tools(tmp_path: Path) -> None:
    """Interleaved thinking and tool calls collapse into one group, break cleanly on
    interim narration or steer, and survive TransportRetry without losing prior tools."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ThinkingDelta("locate files\n"),
                ToolCallStarted(name="Glob", call_id="g1", arguments={"pattern": "*.py"}),
                ToolCallFinished(
                    name="Glob",
                    call_id="g1",
                    ok=True,
                    result={"ok": True, "data": {"paths": ["app.py"]}},
                ),
                ThinkingDelta("partial dropped thought"),
                TransportRetry(),
                ThinkingDelta("now edit and test\n"),
                ToolCallStarted(
                    name="Edit",
                    call_id="e1",
                    arguments={"file_path": "app.py", "old_string": "a = 1\n", "new_string": "a = 2\n"},
                ),
                ToolCallFinished(
                    name="Edit",
                    call_id="e1",
                    ok=True,
                    result={"ok": True, "data": {"path": "app.py", "change": "modified"}},
                ),
                SteerInjected((InboxItem(1, "also run tests", "steer"),)),
                ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest"}),
                ToolCallFinished(
                    name="Bash",
                    call_id="b1",
                    ok=True,
                    duration_ms=400,
                    result={"ok": True, "data": {"exit_code": 0, "stdout": "1 passed\n", "stderr": ""}},
                ),
                TextDelta("All fixed and tested.\n"),
                TurnFinished("All fixed and tested.\n", (FileChange("app.py", "modified"),)),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            app.query_one("#input", TextArea).text = "fix app.py"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()

            blocks = _page_blocks(app)
            # Pre-steer thinking + Glob + Edit are grouped into one block;
            # Steer starts a second group for Bash.
            assert blocks[0] == "\n❯ fix app.py"
            assert "▸ 2 steps · 1 search · 1 edit" in blocks[1]
            assert "  ╰─ app.py (+1 -1)" in blocks[1]
            assert "also run tests" in blocks[2]
            assert "▸ 1 step · 1 bash · 400ms" in blocks[3]
            assert "  ╰─ pytest (exit 0)" in blocks[3]
            assert "All fixed and tested." in blocks[4]

            # ctrl+o opens both groups; dropped retry thinking is absent.
            await pilot.press("ctrl+o")
            await pilot.pause()
            expanded = "\n".join(_page_blocks(app))
            assert "locate files" in expanded
            assert "now edit and test" in expanded
            assert "partial dropped thought" not in expanded
            assert "✓ Glob *.py · 1 file" in expanded
            assert "✓ Edit app.py · +1 -1" in expanded
            assert "✓ Bash pytest · exit 0 · 400ms" in expanded

            app._turn_tail.flush()
            lines = transcript_lines(app)
            assert any("locate files" in line for line in lines)

    asyncio.run(scenario())


def test_group_clock_counts_overlapping_tools_once() -> None:
    clock = _FakeClock()
    group = ActivityGroup(clock=clock, palette=None)
    for key in ("a", "b"):
        group.start_tool(key, key, key, {"name": "Read"})
    clock.now += 1
    for key in ("b", "a"):
        group.finish_tool(key, key, key, {"name": "Read", "duration_ms": 1000})
    group.settle()
    assert "1.0s" in group.lines(90)[0]
