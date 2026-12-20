"""Single-question slash commands, their independent streams and display history."""

import asyncio

from rich.cells import cell_len
from tests._agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_entries,
    transcript,
    wait_until,
)

from snow_agent.core.agent_events import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints.tui import AgentTuiApp


def _app(tmp_path, *scripts):
    entry, _ = make_entries(tmp_path)
    created = []

    def factory(entry, tools, **kwargs):
        session = FakeTuiSession(entry, scripts[len(created)])
        created.append(session)
        return session

    app = AgentTuiApp(
        entries=(entry,),
        entry=entry,
        tools=WorkspaceTools(tmp_path),
        session_factory=factory,
    )
    return app, created


def test_required_side_question_and_queue_routing(tmp_path):
    app, sessions = _app(
        tmp_path,
        [[TurnFinished("main-reply", ())]],
        [[TurnFinished("side-only", ())]],
    )

    async def scenario():
        async with app.run_test() as pilot:
            for name in ("/btw", "/side"):
                app._input.set_draft(name)
                await pilot.pause()
                await pilot.press("tab")
                assert app._input.text == name + " "
                await pilot.press("enter")
                assert f"Usage: {name} <question>" in transcript(app)
            assert len(sessions) == 1
            app._input.set_draft("/side first line\n第二行")
            await pilot.press("ctrl+n")
            await wait_until(lambda: "side-only" in transcript(app), pilot)
            assert sessions[1].turn_texts == ["first line\n第二行"]
            assert not app.queued_messages and not sessions[0].turn_texts
            app._input.set_draft("regular")
            await pilot.press("enter")
            await wait_until(lambda: "main-reply" in transcript(app), pilot)
            assert sessions[0].turn_texts == ["regular"]

    asyncio.run(scenario())


def test_tool_streams_stay_inside_their_question(tmp_path):
    main_gate, side_gate = asyncio.Event(), asyncio.Event()
    app, sessions = _app(
        tmp_path,
        [[TextDelta("main running\n"), main_gate, TurnFinished("main done", ())]],
        [
            [
                ThinkingDelta("checking files"),
                ToolCallStarted("Read", "same", {"file_path": "example.py"}),
                side_gate,
                ToolCallFinished("Read", "same", True, result={"ok": True, "data": {}}),
                ToolCallStarted("Bash", "cmd", {"command": "printf diagnostic"}),
                ToolCallFinished(
                    "Bash",
                    "cmd",
                    True,
                    result={"ok": True, "data": {"stdout": "diagnostic-output", "exit_code": 0}},
                ),
                TurnFinished("side answer " + "长内容" * 25, ()),
            ]
        ],
        [
            [
                ToolCallStarted("Read", "same", {"file_path": "other.py"}),
                TurnFailed("model_failure", "side error", (), ()),
            ]
        ],
    )

    async def scenario():
        async with app.run_test(size=(70, 30)) as pilot:
            app.submit_message("main task")
            await wait_until(lambda: sessions[0].running, pilot)
            app._turn_tail.begin_capture()
            app.execute_command("/btw investigate")
            await wait_until(lambda: "example.py" in str(app._side.view.content), pilot)
            assert all(row.startswith("│") for row in app._side.view.content.plain.splitlines())
            app.execute_command("/side different")
            app._input.set_draft("unfinished draft")
            await wait_until(lambda: "side error" in transcript(app), pilot)
            side_gate.set()
            await wait_until(lambda: not app._side.active, pilot)
            assert app.turn_running and app._input.has_focus
            assert app._input.text == "unfinished draft"
            assert not app.queued_messages
            assert "side" not in app._turn_tail.end_capture().render()
            assert "side answer" in transcript(app)
            await pilot.press("ctrl+o")
            text = transcript(app)
            assert "diagnostic-output" in text
            assert text.count("side answer") == text.count("side error") == 1
            assert text.index("other.py") < text.index("side error") < text.index("example.py")
            for block in app._turn_tail.history_blocks[-2:]:
                for width in (23, 42, 72):
                    lines = block.lines(width)
                    assert all(row.startswith("│") and cell_len(row) < width for row in lines)
            await pilot.press("ctrl+o")
            assert "diagnostic-output" not in transcript(app)
            main_gate.set()
            await wait_until(lambda: not app.turn_running, pilot)
            assert "main done" in transcript(app)

    asyncio.run(scenario())


def test_side_stop_switch_and_exit_cleanup(tmp_path):
    app, sessions = _app(
        tmp_path,
        [],
        [[WaitCancel()]],
        [[WaitCancel()]],
        [],
        [[WaitCancel()]],
    )

    async def scenario():
        async with app.run_test() as pilot:
            for index in (1, 2, 4):
                app.execute_command("/btw pending")
                await wait_until(lambda i=index: len(sessions) > i and sessions[i].running, pilot)
                if index == 1:
                    await pilot.press("ctrl+c")
                    await wait_until(lambda: not app._side.active, pilot)
                    assert sessions[1].cancel_requested and not app._exit_window_open
                if index == 2:
                    app.execute_command("/new")
                    await wait_until(lambda: not app._side.active and not app.turn_running, pilot)
                    assert sessions[2].cancel_requested
                    assert not app._side.view.display
        assert sessions[4].cancel_requested

    asyncio.run(scenario())
