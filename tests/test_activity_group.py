"""Unit and integrated tests for the ActivityGroup presentation."""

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
from rich.cells import cell_len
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


def test_activity_group_keeps_recent_tool_window_on_settle() -> None:
    """The compact group keeps its preview and recent calls when the answer starts."""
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

    # The last result lands with no call in flight, and the run goes on: the
    # header stays live until the answer settles the group.
    clock.now += 0.3
    group.finish_tool(
        "c4",
        "✓ Read file4.py · ok\n",
        "✓ Read file4.py · ok\n  ╰─ ok\n",
        {"name": "Read", "ok": True, "envelope": {"ok": True, "data": {}}},
    )
    assert group.needs_clock() is True and group.tick()
    completed = group.lines(90)
    assert completed[0].split()[1] in SPINNER_FRAMES and "Running · 5 steps · 1.3s" in completed[0]
    assert completed[-1] == "  │ ✓ Read file4.py · ok"
    group.settle()
    assert group.needs_clock() is False
    clock.now += 5
    settled_lines = group.lines(90)
    assert settled_lines[0] == "▾ ● Finished · 5 steps · 1.3s  inspecting render modules  (ctrl+o)"
    assert settled_lines[1:] == completed[1:]
    assert len(settled_lines) == len(live_lines)
    assert not group.tick()

    # Committed scrollback omits the interactive (ctrl+o) hint.
    committed = group.commit(90)
    plain_committed = _SGR_RE.sub("", committed)
    assert "(ctrl+o)" not in plain_committed
    assert plain_committed.splitlines() == [
        settled_lines[0].removesuffix("  (ctrl+o)"), *completed[1:]
    ]
    group.set_expanded(True, 90)
    assert "  │ ✓ Glob file0.py · ok" in group.lines(90)
    group.set_expanded(False, 90)
    assert group.lines(90) == settled_lines


def test_settle_preserves_wrapped_read_and_bash_rows() -> None:
    group = ActivityGroup(clock=_FakeClock())
    group.ensure_open_thinking().reel.push("检查本地委派流程")
    calls = [
        ("Grep", "submit_task · 2 matches"),
        ("Read", "config.py · 100 lines"),
        ("Bash", "pwd · exit 0"),
        ("Read", "src/snow_agent/core/delegation.py · 582 lines"),
        ("Read", "src/snow_agent/core/task_store.py · 338 lines"),
        ("Bash", "grep -n 'delegate submit' docs/cli-usage.md · exit 0"),
    ]
    for i, (name, target) in enumerate(calls):
        result = f"✓ {name} {target}"
        group.finish_tool(str(i), result, result, {"name": name})

    before = group.lines(44)
    assert len(before) > 5
    assert "检查本地委派流程" in before[0]
    # The summary stops before the reserved last cell; the scrollback keeps
    # the same row instead of a wider one the live renderer would crop.
    assert before[1] == "  │ … 3 earlier (1 search · 1 read · 1 bas…"
    assert all(row.cell_len <= 43 for row in group.rich_lines(44))
    group.settle()
    assert group.lines(44) == ["▾ ● " + before[0].split(" ", 2)[2].replace("Running", "Finished"), *before[1:]]
    assert group.commit(44).splitlines() == group.lines(44)


def test_running_header_keeps_its_clock_between_tool_batches() -> None:
    """No call is in flight and the run goes on: the header keeps its spinner and
    clock while the model thinks, and only the settle makes it static."""
    clock = _FakeClock()
    group = ActivityGroup(clock=clock)
    group.finish_tool("r1", "✓ Read a.py · 10 B", "✓ Read a.py · 10 B", {"name": "Read"})
    group.ensure_open_thinking().reel.push("checking the next step\n")

    assert group.lines(80) == ["▾ ⠋ Running · 1 step  checking the next step", "  │ ✓ Read a.py · 10 B"]
    assert group.needs_clock() and group.tick()
    clock.now += 0.26
    assert group.lines(80) == [
        "▾ ⠹ Running · 1 step · 260ms  checking the next step",
        "  │ ✓ Read a.py · 10 B",
    ]
    # The page animates; the rows that leave for the scrollback do not.
    assert group.commit(80).splitlines() == [
        "▾ ● Running · 1 step · 260ms  checking the next step",
        "  │ ✓ Read a.py · 10 B",
    ]

    group.settle()
    assert not group.needs_clock() and not group.tick()
    assert group.lines(80)[0] == "▾ ● Finished · 1 step · 260ms  checking the next step  (ctrl+o)"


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


def test_handoff_rows_turn_with_the_run_until_the_group_settles() -> None:
    """A call that handed its work to the background (the command or subagent is
    still running) turns its mark while the group runs. The scrollback and the
    settled group keep the handoff mark; finished rows of other kinds never turn."""
    clock = _FakeClock()
    group = ActivityGroup(clock=clock)
    group.start_tool("b1", "◌ Bash sleep 30 …\n", "◌ Bash sleep 30 …\n", {"name": "Bash"})
    handoff = "⟳ Bash [bg-1] sleep 30 · backgrounded [bg-1]\n"
    group.finish_tool(
        "b1",
        handoff,
        handoff,
        {
            "name": "Bash",
            "ok": True,
            "envelope": {"ok": True, "data": {"backgrounded": True, "command_id": "bg-1"}},
        },
    )
    group.start_tool("r1", "◌ Read a.py …\n", "◌ Read a.py …\n", {"name": "Read"})
    group.finish_tool(
        "r1",
        "✓ Read a.py · 1 line\n",
        "✓ Read a.py · 1 line\n",
        {"name": "Read", "ok": True, "envelope": {"ok": True, "data": {"lines": [1]}}},
    )
    assert group.lines(80)[1:] == [
        "  │ ⠋ Bash [bg-1] sleep 30 · backgrounded [bg-1]",
        "  │ ✓ Read a.py · 1 line",
    ]
    clock.now += 0.12
    assert group.lines(80)[1].startswith("  │ ⠙ Bash [bg-1]")
    assert "⟳ Bash [bg-1]" in group.commit(80)
    group.settle()
    assert group.lines(80)[1:] == [
        "  │ ⟳ Bash [bg-1] sleep 30 · backgrounded [bg-1]",
        "  │ ✓ Read a.py · 1 line",
    ]


def test_activity_group_earlier_calls_aggregate_edits_and_surface_warnings() -> None:
    """Multiple edits to one file merge diff counts; colliding basenames disambiguate;
    interrupted Bash calls take priority among earlier calls."""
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
    for i in range(3):
        label = f"✓ Bash check-{i} · exit 0"
        group.finish_tool(f"check-{i}", label, label, {
            "name": "Bash", "arguments": {"command": f"check-{i}"},
            "envelope": {"ok": True, "data": {"exit_code": 0}},
        })
    before = group.lines(110)
    group.settle()

    lines = group.lines(110)
    assert len(lines) == len(before) == 5
    assert lines[0] == "▾ ● Finished · 7 steps  (ctrl+o)"
    assert lines[1] == (
        "  │ … 4 earlier (3 edit · 1 bash) · a/render.py (+4 -2) · b/render.py (+1 -1)"
        " · sleep 60 (timed out)"
    )
    assert lines[2:] == before[2:] == [f"  │ ✓ Bash check-{i} · exit 0" for i in range(3)]

    narrow = group.lines(68)
    assert narrow[1].endswith(" · sleep 60 (timed out) · +2 more")
    assert narrow[2:] == before[2:]
    assert all(row.cell_len <= 44 for row in group.rich_lines(44))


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
    """Interleaved thinking and tool calls share one group, break cleanly on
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
        async with app.run_test(size=(100, 32)) as pilot:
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
            assert "Finished · 2 steps" in blocks[1]
            assert "now edit and test" in blocks[1]
            assert "  │ ✓ Glob *.py · 1 file\n  │ ✓ Edit app.py · +1 -1" in blocks[1]
            assert "also run tests" in blocks[2]
            assert "Finished · 1 step · 400ms" in blocks[3]
            assert "  │ ✓ Bash pytest · exit 0 · 400ms" in blocks[3]
            assert "All fixed and tested." in blocks[4]

            # ctrl+o opens both groups; dropped retry thinking is absent. The
            # redraw overflows the page, so the oldest blocks move into the
            # scrollback: check the whole terminal buffer, each row once.
            await pilot.press("ctrl+o")
            await pilot.pause()
            page = "\n".join(_page_blocks(app))
            expanded = f"{_SGR_RE.sub('', app.transcript_text)}\n{page}"
            for needle in ("locate files", "now edit and test", "✓ Glob *.py · 1 file"):
                assert expanded.count(needle) == 1, needle
            assert "✓ Bash pytest · exit 0 · 400ms" in page
            assert "partial dropped thought" not in expanded
            assert "✓ Edit app.py · +1 -1" in expanded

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


def test_opened_group_folds_the_same_rows_into_the_scrollback() -> None:
    """An opened group stays inside the page width; the scrollback keeps its rows.

    The page reserves the last cell: thinking and tool details fold at the
    page width, and rows that leave the page keep those breaks.
    """
    group = ActivityGroup()
    trace = "定位配置文件并核对内容" * 40 + "\n" + "检查调用链路" * 40
    group.ensure_open_thinking().reel.push(trace)
    running = "\n◌ Glob *.py …\n"
    group.start_tool("g1", running, running + "  ╰─ running…\n", {"name": "Glob"})
    done = "\n✓ Glob *.py · 1 file\n"
    group.finish_tool("g1", done, done, {"name": "Glob"})
    group.settle()
    group.set_expanded(True, 100)
    page = group.lines(100)
    assert len(page) > 8
    assert max(map(cell_len, page)) <= 99
    assert group.commit(100).splitlines() == page
