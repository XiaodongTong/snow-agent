"""Chat transcript, automatic Bash delivery and session cleanup."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Static

from _agent_tui_harness import (
    make_entries,
    press_enter_and_finish,
    transcript,
    type_text,
    wait_until,
)
from _platform_checks import probe_pid, shell_command
from snow_agent.core import agent_loop
from snow_agent.core.agent_background import (
    BackgroundCommandInfo,
    BackgroundNotification,
)
from snow_agent.core.agent_loop import (
    AgentSession,
    BackgroundNotificationDelivered,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
)
from snow_agent.core.agent_session_store import ReplayTurn
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.model_adapter import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextPart,
    ToolCallPart,
)
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import (
    ToolCall as AdapterToolCall,
)
from snow_agent.entrypoints.agent_tui.chat_app import AgentTuiApp
from snow_agent.entrypoints.agent_tui.status import activity_status
from snow_agent.entrypoints.agent_tui.transcript import TranscriptWriter


class _Recorder:
    def __init__(self) -> None:
        self.chunks: list[str] = []

    def emit(self, chunk: str) -> None:
        self.chunks.append(chunk)

    @property
    def text(self) -> str:
        return "".join(self.chunks)

    @property
    def lines(self) -> list[str]:
        return self.text.splitlines()


def _make_writer(*, width: int = 120, tool_detail: bool = False, final_only: bool = False):
    rec = _Recorder()
    writer = TranscriptWriter(rec.emit, width=width, palette=None)
    writer.tool_detail = tool_detail
    writer.final_only = final_only
    return writer, rec


class _ScriptedAdapter:
    def __init__(self, steps: list[Any]) -> None:
        self._steps = list(steps)
        self.requests: list[list[NeutralMessage]] = []

    async def stream(
        self,
        history: list[NeutralMessage],
        tools: list[dict[str, Any]],
        api_key: str,
        *,
        thinking: Any = None,
    ) -> AsyncIterator[Any]:
        del tools, api_key, thinking
        self.requests.append(list(history))
        assert self._steps, "scripted adapter exhausted"
        step = self._steps.pop(0)
        if callable(step):
            step = step(history)
        for item in step:
            if isinstance(item, tuple) and item[0] == "sleep":
                await asyncio.sleep(item[1])
                continue
            yield item


def _tool_step(call: AdapterToolCall) -> list[Any]:
    return [
        call,
        AssistantDone(
            NeutralMessage(
                "assistant",
                (
                    ToolCallPart(
                        call.call_id, call.name, call.arguments, json.dumps(call.arguments)
                    ),
                ),
            )
        ),
        StreamDone(),
    ]


def _reply_step(text: str) -> list[Any]:
    return [
        AdapterTextDelta(text),
        AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
        StreamDone(),
    ]


def _assert_pid_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            probe_pid(pid)
        except OSError:
            return
        time.sleep(0.05)
    pytest.fail(f"pid {pid} still alive")


def _wait_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.03)
    pytest.fail(f"{path} did not appear")


# ---- transcript rendering (handoff, completion, ctrl+o, ctrl+t, cancel) -----


def test_transcript_renders_handoff_and_completion_as_distinct_append_only_rows() -> None:
    writer, rec = _make_writer(width=120, tool_detail=False)

    async def drive() -> None:
        writer.begin_turn("run tests")
        await writer.show_event(
            ToolCallStarted(name="Bash", call_id="c1", arguments={"command": "pytest -q"})
        )
        await writer.show_event(
            ToolCallFinished(
                name="Bash",
                call_id="c1",
                ok=True,
                duration_ms=30000,
                result={
                    "ok": True,
                    "data": {
                        "backgrounded": True,
                        "command_id": "bg-1",
                        "pid": 4321,
                        "status": "running",
                        "stdout": "collecting tests...\nrunning suite A\n",
                        "stderr": "",
                        "truncated": False,
                    },
                },
            )
        )
        # Snapshot already-printed chunks before completion arrives
        chunks_after_handoff = list(rec.chunks)
        notif = BackgroundNotification(
            command_id="bg-1",
            command="pytest -q",
            pid=4321,
            exit_code=0,
            stdout="collecting tests...\n12 passed\n",
            stderr="",
            timed_out=False,
            truncated=True,
            note=None,
            duration_ms=62000,
            seq=1,
        )
        await writer.show_event(BackgroundNotificationDelivered(notifications=(notif,)))
        # Earlier printed chunks were never mutated
        assert rec.chunks[: len(chunks_after_handoff)] == chunks_after_handoff

    asyncio.run(drive())
    lines = rec.lines
    assert any("⟳ Bash pytest -q · running · 30.0s" in ln for ln in lines)
    assert any("╰─ running suite A" in ln for ln in lines)
    assert any("✓ Bash pytest -q · exit 0 · truncated · 1m 2s" in ln for ln in lines)


def test_transcript_background_honors_tool_detail_and_final_only() -> None:
    # Expanded detail (ctrl+o)
    writer_detail, rec_detail = _make_writer(width=160, tool_detail=True)
    notif_fail = BackgroundNotification(
        command_id="bg-2",
        command="make build",
        pid=5555,
        exit_code=2,
        stdout="compiling...\n",
        stderr="error: missing symbol\n",
        timed_out=False,
        truncated=False,
        note=None,
        duration_ms=45200,
        seq=2,
    )
    writer_detail.show_background_completed(notif_fail)
    assert any("● Bash make build · exit 2 · 45.2s" in ln for ln in rec_detail.lines)
    assert "bg-2" not in rec_detail.text and "pid 5555" not in rec_detail.text
    assert any("error: missing symbol" in ln for ln in rec_detail.lines)

    # Final-only (ctrl+t): hides the backgrounded handoff and every completed
    # command (exit 0 and non-zero alike), shows a time limit & cancelled
    writer_final, rec_final = _make_writer(width=160, final_only=True)

    async def drive_final() -> None:
        await writer_final.show_event(
            ToolCallStarted(name="Bash", call_id="c1", arguments={"command": "sleep 60"})
        )
        await writer_final.show_event(
            ToolCallFinished(
                name="Bash",
                call_id="c1",
                ok=True,
                duration_ms=30000,
                result={
                    "ok": True,
                    "data": {
                        "backgrounded": True,
                        "command_id": "bg-1",
                        "pid": 1001,
                        "status": "running",
                        "stdout": "working\n",
                        "stderr": "",
                        "truncated": False,
                    },
                },
            )
        )
        ok_notif = BackgroundNotification(
            command_id="bg-1",
            command="sleep 60",
            pid=1001,
            exit_code=0,
            stdout="ok\n",
            stderr="",
            timed_out=False,
            truncated=False,
            note=None,
            duration_ms=60000,
            seq=1,
        )
        await writer_final.show_event(BackgroundNotificationDelivered(notifications=(ok_notif,)))
        assert rec_final.text == ""  # both handoff and exit 0 suppressed in final-only

        await writer_final.show_event(BackgroundNotificationDelivered(notifications=(notif_fail,)))
        assert rec_final.text == ""  # a non-zero exit is a result, hidden like exit 0

        timed_out = BackgroundNotification(
            command_id="bg-4",
            command="make test",
            pid=6666,
            exit_code=-15,
            stdout="",
            stderr="",
            timed_out=True,
            truncated=False,
            note="The command exceeded the 86400s hard runtime limit.",
            duration_ms=45200,
            seq=3,
        )
        await writer_final.show_event(BackgroundNotificationDelivered(notifications=(timed_out,)))
        assert "⊘ Bash make test · timed out · 45.2s" in rec_final.text

        # TurnCancelled with terminated background command always prints!
        cancelled_bg = BackgroundCommandInfo(
            command_id="bg-3",
            command="sleep 99",
            pid=7777,
            status="cancelled",
            started_at=0.0,
            backgrounded_at=1.0,
            ended_at=2.0,
            foreground_wait_seconds=1,
            hard_timeout_seconds=86400,
            duration_ms=2000,
        )
        await writer_final.show_event(TurnCancelled((), terminated_background=(cancelled_bg,)))

    asyncio.run(drive_final())
    assert "⊘ Bash sleep 99 · cancelled · 2.0s" in rec_final.text


def test_bash_handoff_leaves_idle_and_busy_status_unchanged() -> None:
    class _StubChat:
        goal_snapshot = None
        goal_running = False
        stopping = False
        turn_running = False
        current_tool = None
        streaming_thinking = False
        pending_steers = ()
        pending_queues = ()
        queue_paused = False
        last_outcome = ""
        background_running_count = 2

    chat = _StubChat()
    idle_text, idle_cls = activity_status(chat, 80, None)  # type: ignore[arg-type]
    assert idle_cls == "status-idle"
    assert idle_text == ""

    chat.turn_running = True
    chat.current_tool = "Read"
    busy_text, busy_cls = activity_status(chat, 80, None)  # type: ignore[arg-type]
    assert busy_cls == "status-busy"
    assert "running…" in busy_text
    assert "bg" not in busy_text
    assert "ctrl+c stop" in busy_text


def _make_real_tui_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: list[Any]
) -> tuple[AgentTuiApp, _ScriptedAdapter, WorkspaceTools]:
    first, second = make_entries(tmp_path)
    adapter = _ScriptedAdapter(steps)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    tools = WorkspaceTools(ws)

    def session_factory(
        entry: Any, t: Any, thinking: Any = None, initial_history: Any = ()
    ) -> AgentSession:
        return AgentSession(
            entry, t, thinking=thinking, initial_history=tuple(initial_history)
        )

    app = AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=tools,
        workspace=ws,
        session_factory=session_factory,
    )
    return app, adapter, tools


def test_tui_bash_handoff_and_auto_delivery_without_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_bg = AdapterToolCall(
        call_id="c_bg",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo live-line-1; sleep 2.2; echo live-line-2",
                "echo live-line-1; Start-Sleep -Milliseconds 2200; echo live-line-2",
            ),
            "timeout": 1,
        },
    )
    app, adapter, tools = _make_real_tui_app(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_bg),
            _reply_step("tests started"),
            _reply_step("tests finished cleanly"),
        ],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "start slow cmd")
            await press_enter_and_finish(app, pilot)

            assert tools.background.running_count == 1
            assert not app.query_one("#status", Static).display
            assert not app._subagent_view.display
            assert app._activity_timer is None
            assert not any(item["name"] == "/bg" for item in app.slash_candidates())
            assert not any(name == "Background" for name, _ in app._session_info())
            assert "bg-1" not in transcript(app)
            assert "/bg" not in transcript(app)

            await wait_until(
                lambda: "tests finished cleanly" in transcript(app) and not app.turn_running,
                pilot,
                timeout=8.0,
            )
            assert tools.background.running_count == 0
            assert "✓ Bash" in transcript(app)
            assert "bg-1" not in transcript(app)
            assert len(adapter.requests) == 3
            delivery = adapter.requests[-1][-1]
            assert "[Background Bash Completed: bg-1]" in delivery["content"]
            assert "live-line-2" in delivery["content"]

            writer, replay = _make_writer()
            writer.replay_session(
                "session", [ReplayTurn((delivery,), (), None)], total_turns=1, model_id="model"
            )
            assert "live-line-2" in replay.text
            assert "bg-1" not in replay.text

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_tui_new_session_terminates_local_background_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_1 = AdapterToolCall(
        call_id="c1",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > p1.pid; sleep 30",
                "Set-Content -Encoding ascii p1.pid $PID; sleep 30",
            ),
            "timeout": 1,
        },
    )
    app, _adapter, tools = _make_real_tui_app(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_1),
            _reply_step("started p1"),
        ],
    )
    ws = tmp_path / "ws"

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "start p1")
            await press_enter_and_finish(app, pilot)
            pid = int(_wait_file(ws / "p1.pid"))
            assert tools.background.running_count == 1
            await type_text(pilot, "/new")
            await pilot.press("enter")
            await wait_until(lambda: tools.background.running_count == 0, pilot, timeout=5.0)
            _assert_pid_gone(pid)

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_tui_goal_paused_holds_background_notifications_until_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While Goal is paused, earlier background commands continue running and finish
    without triggering a model turn; resuming the Goal delivers the pending result."""
    call_bg = AdapterToolCall(
        call_id="c_gbg",
        name="Bash",
        arguments={
            "command": shell_command(
                "sleep 1.6; echo goal-bg-done > marker.txt",
                "Start-Sleep -Milliseconds 1600; Set-Content -Encoding ascii marker.txt goal-bg-done",
            ),
            "timeout": 1,
        },
    )
    app, adapter, tools = _make_real_tui_app(
        tmp_path,
        monkeypatch,
        [
            # Round 1 worker starts bg-1 and ends Turn 1
            _tool_step(call_bg),
            _reply_step("started bg-1"),
            # After /goal resume: bg-1 notification delivered, then round prompt
            _reply_step("saw bg-1 finished"),
            _reply_step("all ready"),
        ],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "/goal --no-review --check \"test -f marker.txt\" make marker")
            await pilot.press("enter")
            # Wait until bg-1 is running AND Turn 1 finished (Goal waiting for bg-1)
            await wait_until(
                lambda: tools.background.running_count == 1
                and "started bg-1" in transcript(app),
                pilot,
                timeout=5.0,
            )
            # Pause Goal while waiting for bg-1!
            app._chat.pause_goal()
            await wait_until(
                lambda: app._chat.goal_snapshot is not None
                and app._chat.goal_snapshot.status == "paused"
                and not app.turn_running,
                pilot,
                timeout=5.0,
            )
            # bg-1 keeps running while paused and finishes!
            await wait_until(
                lambda: tools.background.running_count == 0
                and tools.background.has_pending_deliveries,
                pilot,
                timeout=5.0,
            )
            # Wait briefly and verify NO model turn was triggered while Goal is paused!
            await pilot.pause(0.25)
            assert len(adapter.requests) == 2
            assert app.turn_running is False
            assert "✓ Bash" in transcript(app)

            # Resume Goal -> delivers bg-1 result and achieves the goal!
            await type_text(pilot, "/goal resume")
            await pilot.press("enter")
            await wait_until(
                lambda: app._chat.goal_snapshot is not None
                and app._chat.goal_snapshot.status == "achieved"
                and not app.turn_running,
                pilot,
                timeout=6.0,
            )
            assert not tools.background.has_pending_deliveries

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_tui_idle_interleaves_queued_user_messages_and_bg_notifications_in_arrival_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When idle (or resuming from pause), queued user messages and background
    completion notifications open new turns in strict arrival order."""
    app, adapter, tools = _make_real_tui_app(
        tmp_path,
        monkeypatch,
        [
            _reply_step("reply-1"),
            _reply_step("reply-2"),
            _reply_step("reply-3"),
        ],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            # Pause inbox & notifications so we can enqueue in exact order:
            # 1) user queue Q1 (seq 1)
            # 2) bg notification N1 (seq 2)
            # 3) a completed subagent (seq 3)
            # 4) user queue Q2 (seq 4)
            rt = app._chat.runtime
            rt._state.inputs.inbox_paused = True
            rt._state.inputs.notifications_paused = True
            q1 = rt._state.inputs.inbox.enqueue("first user msg", "queue")
            n1 = BackgroundNotification(
                command_id="bg-1",
                command="echo ok",
                pid=1111,
                exit_code=0,
                stdout="ok\n",
                stderr="",
                timed_out=False,
                truncated=False,
                note=None,
                duration_ms=1500,
                seq=rt._state.inputs.inbox.allocate_seq(),
            )
            tools.background._pending_deliveries.append(n1)
            child_result = {
                "ok": True,
                "data": {
                    "role": "explore", "run_id": "sub-1", "status": "completed",
                    "reply": "child evidence",
                },
            }
            tools.background.start_subagent("sub-1")
            tools.background.finish_subagent(
                "sub-1", "explore", "completed", child_result, deliver=True
            )
            n2 = tools.background.pending_deliveries()[-1]
            q2 = rt._state.inputs.inbox.enqueue("second user msg", "queue")
            assert q1.id < n1.seq < n2.seq < q2.id

            app._chat.resume()
            await wait_until(
                lambda: "reply-3" in transcript(app) and not app.turn_running,
                pilot,
                timeout=5.0,
            )
            assert len(adapter.requests) == 3
            req_last_user = [
                "".join(
                    p.text
                    for p in req[-1].parts
                    if isinstance(p, TextPart)
                )
                for req in adapter.requests
            ]
            assert req_last_user[0] == "first user msg"
            notifications = [message["content"] for message in adapter.requests[1][-2:]]
            assert "[Background Bash Completed: bg-1]" in notifications[0]
            assert "[Background Subagent Completed: sub-1]" in notifications[1]
            assert req_last_user[2] == "second user msg"

    try:
        asyncio.run(scenario())
    finally:
        tools.close()
