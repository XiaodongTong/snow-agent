"""Live notification routing through the host socket, connection and TUI adapter."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from _agent_tui_harness import isolated_models_path, make_entries
from snow_agent.core import agent_goal as goal
from snow_agent.core import agent_live as live
from snow_agent.core import agent_runtime as rt
from snow_agent.core import chat_connection
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.errors import SnowError
from snow_agent.entrypoints.agent_tui.session import ChatSession
from snow_agent.runtime.session_host import SessionHost
from test_agent_notify import record_notifications


@asynccontextmanager
async def _host(root):
    root.mkdir(exist_ok=True)
    runtime = rt.AgentRuntime.open(
        rt.RuntimeSpec(
            cwd=root,
            config_path=isolated_models_path(root, make_entries(root)[0]),
            capabilities=rt.INTERACTIVE_CAPABILITIES,
        )
    )
    host = SessionHost(runtime, "")
    live.directory(create=True)
    path = live.endpoint(runtime.session_id)
    try:
        async with await asyncio.start_unix_server(host.handle, path):
            yield host
    finally:
        path.unlink(missing_ok=True)
        await runtime.close()


class Terminal:
    def __init__(self, connection):
        self.connection = connection
        self.view = Mock(show_event=AsyncMock())
        self.chat = ChatSession(
            runtime=connection, presentation=self.view, changed=lambda: None, exit_chat=lambda: None
        )
        self.events = asyncio.Queue()
        connection.subscribe(self.events.put_nowait)
        self.chat.attach_loop()

    @classmethod
    async def attach(cls, host):
        spec = rt.RuntimeSpec(session_id=host.runtime.session_id)
        return cls(await asyncio.to_thread(chat_connection.ChatConnection, spec))

    async def through(self, marker):
        # FIFO barrier after presentation. Never infer delivery from a sleep.
        while (await asyncio.wait_for(self.events.get(), 3)) != marker:
            pass

    async def detach(self, host):
        host.changed.clear()
        await self.chat.shutdown()
        await asyncio.wait_for(host.changed.wait(), 3)


@pytest.mark.parametrize("outcome", ["finished", "failed"])
def test_two_terminals_share_one_notification(tmp_path, monkeypatch, outcome):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path) as host:
            sid = host.runtime.session_id
            first = await Terminal.attach(host)
            second = await Terminal.attach(host)
            host.chat.observe(rt.TurnStarted(sid, 1, "private prompt", "user"))
            end = rt.TurnEnded(
                sid,
                1,
                outcome,
                "user",
                reply="## Done\n**now**\n```\nsecret\n```" if outcome == "finished" else "",
                error=SnowError("test_error", "private") if outcome == "failed" else None,
            )
            host.chat.observe(end)
            for terminal in (first, second):
                await terminal.through(end)
                terminal.view.finish_turn.assert_called_once()
                await terminal.detach(host)

    asyncio.run(scenario())
    body = "Done now" if outcome == "finished" else "Turn failed [test_error]"
    assert posted == [(body, tmp_path.name)]


@pytest.mark.parametrize("status", ["paused", "achieved"])
def test_goal_terminal_is_live_only(tmp_path, monkeypatch, status):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path) as host:
            sid = host.runtime.session_id
            machine = goal.GoalStateMachine(
                objective="**make** `a.md`", criteria=goal.GoalCriteria(), budget=goal.GoalBudget()
            )
            machine.start()
            terminal = await Terminal.attach(host)
            peer = await Terminal.attach(host)
            worker = goal.GoalWorkerEvent(1, TurnFinished("worker only", ()))
            host.chat.observe(rt.GoalEventObserved(sid, 1, worker))
            state = goal.GoalStateChanged(replace(machine.snapshot(), status=status))
            host.chat.observe(rt.GoalEventObserved(sid, 1, state))
            end = rt.TurnEnded(sid, 1, "finished" if status == "achieved" else "cancelled", "goal")
            host.chat.observe(end)
            await terminal.through(end)
            await peer.through(end)
            peer.view.goal_terminal.assert_called_once_with(state.snapshot)
            assert posted == [(f"Goal {status} · make a.md", tmp_path.name)]
            rejoined = await Terminal.attach(host)
            marker = rt.RuntimeNote(sid, "caught up")
            host.chat.observe(marker)
            await rejoined.through(marker)
            rejoined.view.goal_terminal.assert_called_once_with(state.snapshot)
            await terminal.detach(host)
            await peer.detach(host)
            await rejoined.detach(host)

    asyncio.run(scenario())
    assert posted == [(f"Goal {status} · make a.md", tmp_path.name)]


def test_switch_transfers_notification_and_isolates_run_ids(tmp_path, monkeypatch):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path / "old") as old, _host(tmp_path / "new") as new:
            sid, destination = old.runtime.session_id, new.runtime.session_id
            switching = await Terminal.attach(old)
            staying = await Terminal.attach(old)
            start = rt.TurnStarted(sid, 1, "old prompt", "user")
            old.chat.observe(start)
            await switching.through(start)

            # Reserve the real stream off-loop so this loop can serve its greeting.
            binding = await asyncio.to_thread(chat_connection.Binding, destination)
            old.changed.clear()
            with monkeypatch.context() as patch:
                patch.setattr(chat_connection, "_connect", lambda spec: binding)
                switching.connection.switch(rt.RuntimeSpec(session_id=destination), "resume", None)
            await asyncio.wait_for(old.changed.wait(), 3)

            # Local operation in the new session shares the old run number.
            compact = rt.TurnEnded(destination, 1, "finished", "user")
            new.chat.observe(compact)
            await switching.through(compact)
            end = rt.TurnEnded(sid, 1, "finished", "user", reply="old answer")
            old.chat.observe(end)
            await staying.through(end)
            assert posted == [("old answer", "old")]
            new.chat.observe(rt.TurnStarted(destination, 2, "new prompt", "user"))
            end = rt.TurnEnded(destination, 2, "finished", "user", reply="new answer")
            new.chat.observe(end)
            await switching.through(end)
            await switching.detach(new)
            await staying.detach(old)

    asyncio.run(scenario())
    assert posted == [("old answer", "old"), ("new answer", "new")]


@pytest.mark.parametrize("after_commit", [False, True])
def test_rejoin_before_end_even_without_replayed_start(tmp_path, monkeypatch, after_commit):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path) as host:
            sid = host.runtime.session_id
            first = await Terminal.attach(host)
            start = rt.TurnStarted(sid, 1, "prompt", "user")
            host.chat.observe(start)
            await first.through(start)
            await first.detach(host)
            if after_commit:
                host.chat.observe(rt.TurnCommitted(sid, 1, 1, "prompt", "reply", (), False, "user"))
            second = await Terminal.attach(host)
            end = rt.TurnEnded(sid, 1, "finished", "user", reply="reply")
            host.chat.observe(end)
            await second.through(end)
            assert second.view.begin_turn.call_count == int(not after_commit)
            await second.detach(host)

    asyncio.run(scenario())
    assert posted == [("reply", tmp_path.name)]


@pytest.mark.parametrize("setting", ["SNOW_AGENT_NOTIFY", "TMUX", "STY", "TERM_PROGRAM"])
def test_silent_subscriber_cannot_take_notification(tmp_path, monkeypatch, setting):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path) as host:
            sid = host.runtime.session_id
            with monkeypatch.context() as patch:
                patch.setenv(setting, "0" if setting == "SNOW_AGENT_NOTIFY" else "unsupported")
                silent = await Terminal.attach(host)
            host.chat.observe(rt.TurnStarted(sid, 1, "one", "user"))
            first = rt.TurnEnded(sid, 1, "finished", "user", reply="silent")
            host.chat.observe(first)
            await silent.through(first)
            assert not posted
            active = await Terminal.attach(host)
            silent.connection.on_notify = Mock()
            host.chat.observe(rt.TurnStarted(sid, 2, "two", "user"))
            end = rt.TurnEnded(sid, 2, "finished", "user", reply="active")
            host.chat.observe(end)
            await silent.through(end)
            await active.through(end)
            silent.connection.on_notify.assert_not_called()
            await silent.detach(host)
            await active.detach(host)

    asyncio.run(scenario())
    assert posted == [("active", tmp_path.name)]


def test_offline_goal_and_cancelled_turn_stay_silent_on_reconnect(tmp_path, monkeypatch):
    posted = record_notifications(monkeypatch)

    async def scenario():
        async with _host(tmp_path) as host:
            sid = host.runtime.session_id
            machine = goal.GoalStateMachine(
                objective="target", criteria=goal.GoalCriteria(), budget=goal.GoalBudget()
            )
            machine.start()
            machine.pause(goal.STOP_USER_PAUSED)
            paused = rt.GoalEventObserved(sid, 1, goal.GoalStateChanged(machine.snapshot()))
            host.chat.observe(paused)
            host.chat.observe(rt.TurnEnded(sid, 1, "cancelled", "goal"))
            terminal = await Terminal.attach(host)
            await terminal.through(paused)
            host.chat.observe(rt.TurnStarted(sid, 2, "stop", "user"))
            cancelled = rt.TurnEnded(sid, 2, "cancelled", "user")
            host.chat.observe(cancelled)
            await terminal.through(cancelled)
            assert posted == []
            machine.resume()
            machine.achieve()
            achieved = rt.GoalEventObserved(sid, 3, goal.GoalStateChanged(machine.snapshot()))
            host.chat.observe(achieved)
            host.chat.observe(achieved)
            end = rt.TurnEnded(sid, 3, "finished", "goal")
            host.chat.observe(end)
            await terminal.through(end)
            await terminal.detach(host)

    asyncio.run(scenario())
    assert posted == [("Goal achieved · target", tmp_path.name)]
