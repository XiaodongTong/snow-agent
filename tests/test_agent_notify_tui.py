"""Desktop notification decisions of the real ChatSession.

The notifiers are replaced with recorders, so assertions cover only the
decision layer: which turn outcomes and Goal end states notify with which
reply or objective, which stay silent, and that Goal worker rounds never
notify per round.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import (
    TextDelta,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_runtime import (
    TurnEnded,
    TurnPersistenceFailed,
    TurnStarted,
)
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.errors import SnowError
from snow_agent.entrypoints.agent_tui import session as session_module
from snow_agent.entrypoints.agent_tui.session import ChatSession

ACHIEVED_REPLY = (
    '{"verdict": "achieved", "summary": "goal met", "gaps": [], "evidence": ["a.md"]}'
)


@pytest.fixture
def recorders(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    """Replace both chat notifiers with sync recorders of (arg, kwargs)."""
    turns: list[Any] = []
    goals: list[Any] = []

    def record_turn(
        outcome: str, *, error: Any = None, workspace: Any = None, reply: str = ""
    ) -> bool:
        turns.append((outcome, {"error": error, "workspace": workspace, "reply": reply}))
        return True

    def record_goal(status: str, *, workspace: Any = None, objective: str = "") -> bool:
        goals.append((status, {"workspace": workspace, "objective": objective}))
        return True

    monkeypatch.setattr(session_module, "notify_chat_turn", record_turn)
    monkeypatch.setattr(session_module, "notify_chat_goal", record_goal)
    return turns, goals


async def _submit(app: Any, pilot: Any, draft: str) -> None:
    app.query_one("#input", TextArea).text = draft
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


async def _settle(app: Any, pilot: Any) -> None:
    await pilot.pause()
    await pilot.pause()


def test_finished_turn_notifies_once_with_workspace(
    tmp_path: Path, recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TextDelta("Done.\n"), TurnFinished("Done.\n", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "hello")
            await _settle(app, pilot)

    asyncio.run(scenario())
    # The adapter hands over the reply verbatim; abbreviating it is the notifier's job.
    assert turns == [
        ("finished", {"error": None, "workspace": app._chat.runtime.cwd, "reply": "Done.\n"})
    ]
    assert goals == []


def test_failed_turn_notifies_the_error_code_once(
    tmp_path: Path, recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TurnFailed("model_auth_failed", "The endpoint rejected the credentials.", ("Check the key file.",), ())]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await _submit(app, pilot, "task")
            await _settle(app, pilot)

    asyncio.run(scenario())
    (call,) = turns
    assert call[0] == "failed"
    error = call[1]["error"]
    assert error is not None and error.code == "model_auth_failed"
    assert call[1]["workspace"] == app._chat.runtime.cwd
    assert call[1]["reply"] == ""
    assert goals == []


def test_cancelled_turn_stays_silent(
    tmp_path: Path, recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TextDelta("part"), WaitCancel(), TurnCancelled(())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "long task"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            await _settle(app, pilot)

    asyncio.run(scenario())
    assert turns == []
    assert goals == []


def test_goal_achieved_notifies_goal_only(
    tmp_path: Path, recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    first, second = make_entries(tmp_path)
    worker = FakeTuiSession(
        first, [[TurnFinished(reply="made a.md", files=(FileChange("a.md", "created"),))]]
    )
    reviewer = FakeTuiSession(first, [[TurnFinished(reply=ACHIEVED_REPLY, files=())]])
    app = make_app(
        tmp_path,
        {first.id: worker},
        first,
        second,
        reviewer_factory=lambda entry, tools: reviewer,
    )

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await type_text(pilot, "/goal make a.md")
            await pilot.press("enter")
            await wait_until(lambda: len(goals) == 1, pilot)
            assert app._chat.goal_snapshot.status == "achieved"
            await _settle(app, pilot)

    asyncio.run(scenario())
    # The Goal reports once with its objective; worker replies stay out of it.
    expected = {"workspace": app._chat.runtime.cwd, "objective": "make a.md"}
    assert goals == [("achieved", expected)]
    # Goal worker rounds and the goal's own TurnEnded never notify per round.
    assert turns == []


def test_goal_budget_pause_notifies_paused_only(
    tmp_path: Path, recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    first, second = make_entries(tmp_path)
    worker = FakeTuiSession(first, [[TurnFinished(reply="tried once", files=())]])
    app = make_app(tmp_path, {first.id: worker}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await type_text(
                pilot,
                '/goal --check "test -f marker.txt" --no-review --max-rounds 1'
                " --max-stalls 5 make the marker",
            )
            await pilot.press("enter")
            await wait_until(lambda: len(goals) == 1, pilot)
            assert app._chat.goal_snapshot.status == "paused"
            await _settle(app, pilot)

    asyncio.run(scenario())
    expected = {"workspace": app._chat.runtime.cwd, "objective": "make the marker"}
    assert goals == [("paused", expected)]
    assert turns == []


# ---- events fed straight into the adapter ---------------------------------------


class _RuntimeStub:
    """Only what ChatSession touches while it is constructed and receives events."""

    cwd = "/w"
    goal_running = False

    def subscribe(self, observer: Any) -> Any:
        self.observer = observer
        return lambda: None


class _PresentationStub:
    def begin_turn(self, text: str) -> None: ...

    def finish_turn(self) -> None: ...


def _fed_session() -> tuple[ChatSession, _RuntimeStub]:
    runtime = _RuntimeStub()
    session = ChatSession(
        runtime=runtime,
        presentation=_PresentationStub(),
        changed=lambda: None,
        exit_chat=lambda: None,
    )
    return session, runtime


def _started(run_id: int, source: str = "user") -> TurnStarted:
    return TurnStarted(session_id="s", run_id=run_id, user_text="hi", source=source)


def test_reply_that_could_not_be_saved_still_announces_itself(
    recorders: tuple[list[Any], list[Any]]
) -> None:
    """Persistence failure ends the turn as finished with an error attached."""
    turns, goals = recorders
    session, runtime = _fed_session()
    save_error = SnowError("session_persist_failed", "could not save")

    runtime.observer(_started(1))
    runtime.observer(
        TurnPersistenceFailed(session_id="s", run_id=1, code=save_error.code, message="m")
    )
    runtime.observer(
        TurnEnded(
            session_id="s",
            run_id=1,
            outcome="finished",
            source="user",
            error=save_error,
            reply="said",
        )
    )

    assert turns == [("finished", {"error": save_error, "workspace": "/w", "reply": "said"})]
    assert goals == []


def test_only_turns_that_started_are_announced(
    recorders: tuple[list[Any], list[Any]]
) -> None:
    turns, goals = recorders
    session, runtime = _fed_session()
    # /compact and the other local operations end a run without starting a turn.
    runtime.observer(TurnEnded(session_id="s", run_id=1, outcome="finished", source="user"))
    runtime.observer(_started(2, source="background"))
    runtime.observer(
        TurnEnded(session_id="s", run_id=2, outcome="finished", source="background")
    )
    # A turn that starts while a Goal runs belongs to the Goal's own report.
    runtime.goal_running = True
    runtime.observer(_started(3))
    runtime.observer(TurnEnded(session_id="s", run_id=3, outcome="finished", source="user"))
    runtime.goal_running = False
    # Each run is announced once: its id is forgotten when it ends.
    runtime.observer(TurnEnded(session_id="s", run_id=2, outcome="finished", source="user"))

    assert turns == [("finished", {"error": None, "workspace": "/w", "reply": ""})]
    assert goals == []
