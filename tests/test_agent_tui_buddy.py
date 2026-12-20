"""Chat companion Buddies: toggling through /buddy and draft handling."""

import asyncio

from tests._agent_tui_harness import (
    FakeTuiSession,
    make_entries,
    transcript,
    wait_until,
)

from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints.tui import AgentTuiApp


def _app(tmp_path):
    entry, _ = make_entries(tmp_path)
    sessions = []

    def factory(entry, tools, **kwargs):
        session = FakeTuiSession(entry, [[TurnFinished("reply", ())]])
        sessions.append(session)
        return session

    app = AgentTuiApp(
        entries=(entry,),
        entry=entry,
        tools=WorkspaceTools(tmp_path),
        session_factory=factory,
    )
    return app, sessions


def test_buddy_commands_clear_the_draft(tmp_path, snow_config):
    app, sessions = _app(tmp_path)

    async def scenario():
        async with app.run_test(size=(96, 30)) as pilot:
            app._input.set_draft("/ask anything")
            await pilot.press("enter")
            await wait_until(lambda: "尚未开启 Buddy" in transcript(app), pilot)
            assert app._input.text == ""
            app._input.set_draft("/buddy")
            await pilot.press("enter")
            await wait_until(lambda: "已开启" in transcript(app), pilot)
            assert app._input.text == ""
            assert "mentor" in app._active_buddies
            app._input.set_draft("/buddy mentor")
            await pilot.press("enter")
            await wait_until(lambda: "已关闭" in transcript(app), pilot)
            assert app._input.text == ""
            assert not app._active_buddies
            app._input.set_draft("/buddy nobody")
            await pilot.press("enter")
            await wait_until(lambda: "No configured Buddy" in transcript(app), pilot)
            assert app._input.text == ""
            assert sessions[0].turn_texts == []

    asyncio.run(scenario())
