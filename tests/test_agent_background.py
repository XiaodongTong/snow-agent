"""Core tests for Bash foreground-wait -> background handoff & completion delivery.

Covers:
- Foreground completion (< timeout) returns directly with zero background record
- Exceeding foreground wait hands off to background and auto-notifies on completion
- Mid-turn safe-boundary delivery without interrupting running tools
- Exactly-once delivery with rollback & re-delivery on TurnFailed / TurnCancelled
- ctrl+c scoping: terminates only the cancelled turn's background commands while
  leaving earlier completed turns' background commands alive to finish and notify
- Resumed session detects orphaned background commands and informs the model
- ``agent run`` waits for background commands, runs follow-up turns, outputs last
  turn's reply, persists turns, and terminates all background commands on exit/cancel
- ``GoalRunner`` holds verification until worker's background commands complete,
  while deterministic ``--check`` commands keep strict hard-timeout termination
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import powershell_child, probe_pid, shell_command
from snow_agent.core import agent_loop, services
from snow_agent.core.agent_background import (
    BG_COMPLETED_HEADER_PREFIX,
    BG_ORPHANED_HEADER_PREFIX,
    BackgroundNotification,
    SubagentNotification,
    find_orphaned_background_commands,
    format_background_notification,
)
from snow_agent.core.agent_goal import (
    GoalBudget,
    GoalCheckFinished,
    GoalCheckStarted,
    GoalCriteria,
    GoalStateMachine,
    GoalWorkerEvent,
)
from snow_agent.core.agent_goal_verify import GoalRunner
from snow_agent.core.agent_loop import (
    AgentSession,
    BackgroundNotificationDelivered,
    LoopLimits,
    ToolCallFinished,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_tools import FileChange, WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import (
    ToolCall as AdapterToolCall,
)

ENTRY = ModelEntry(
    id="gpt-6-luna",
    provider="openai",
    protocol="openai",
    base_url="https://api.example.com/v1",
    model="gpt-6-luna",
    api_key_path=Path("/cfg/k.env"),
)


class _ScriptedAdapter:
    """Fake streaming adapter driven by a list of callables or event lists."""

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
        assert self._steps, "scripted adapter ran out of steps"
        step = self._steps.pop(0)
        if callable(step):
            step = step(history)
        if isinstance(step, Exception):
            raise step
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


def _reply_step(text: str, *, delay: float = 0.0) -> list[Any]:
    out: list[Any] = []
    if delay > 0:
        out.append(("sleep", delay))
    out.extend(
        [
            AdapterTextDelta(text),
            AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
            StreamDone(),
        ]
    )
    return out


def _assert_pid_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            probe_pid(pid)
        except OSError:
            return
        time.sleep(0.05)
    pytest.fail(f"pid {pid} is still alive")


def _wait_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.03)
    pytest.fail(f"{path} did not appear")


def _build_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[Any],
    *,
    initial_history: tuple[NeutralMessage, ...] = (),
) -> tuple[AgentSession, _ScriptedAdapter, WorkspaceTools]:
    adapter = _ScriptedAdapter(steps)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(ENTRY, tools, initial_history=initial_history)
    return session, adapter, tools


# ---- mid-turn safe-boundary injection ---------------------------------------


def test_mid_turn_background_completion_injects_at_safe_boundary_without_interrupting_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background command finishing while another tool executes does NOT
    interrupt that tool; its completion is injected at the next safe boundary."""
    call_bg = AdapterToolCall(
        call_id="c_bg",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo start; sleep 1.4; echo bg-finished",
                "echo start; Start-Sleep -Milliseconds 1400; echo bg-finished",
            ),
            "timeout": 1,
        },
    )
    # Second command finishes in 1s foreground (while bg-1 completes mid-flight!)
    call_fg = AdapterToolCall(
        call_id="c_fg",
        name="Bash",
        arguments={
            "command": shell_command(
                "sleep 0.8; echo fg-done", "Start-Sleep -Milliseconds 800; echo fg-done"
            ),
            "timeout": 5,
        },
    )
    session, adapter, tools = _build_session(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_bg),
            _tool_step(call_fg),
            _reply_step("both done"),
        ],
    )

    async def run() -> list[Any]:
        events = []
        async for ev in session.run_turn("run both", "k"):
            events.append(ev)
        return events

    try:
        events = asyncio.run(run())
        finished_tools = [e for e in events if isinstance(e, ToolCallFinished)]
        assert len(finished_tools) == 2
        assert finished_tools[0].result["data"]["backgrounded"] is True
        assert finished_tools[1].result["data"]["stdout"] == "fg-done\n"
        # Notification was injected cleanly AFTER c_fg finished (safe boundary)
        delivered = [e for e in events if isinstance(e, BackgroundNotificationDelivered)]
        assert len(delivered) == 1
        assert delivered[0].notifications[0].command_id == "bg-1"
        assert "bg-finished" in delivered[0].notifications[0].stdout
        assert isinstance(events[-1], TurnFinished)
        # Model's third request saw both fg tool result and bg-1 completion notification
        last_req_text = "\n".join(
            p.text for m in adapter.requests[-1] for p in m.parts if isinstance(p, TextPart)
        )
        assert last_req_text.count(f"{BG_COMPLETED_HEADER_PREFIX}bg-1]") == 1
        assert [m.role for m in adapter.requests[-1]] == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "user",
        ]
        assert "bg-finished" in last_req_text
        progress = [m.progress for m in session.conversation_history if m.progress]
        assert progress[0].pending_tools == progress[1].pending_tools == (2,)
        assert not progress[0].advanced
        assert progress[2].delivery_for == 2 and progress[2].new_evidence == (5,)
        assert not progress[2].pending_tools and progress[-1].can_finish
        # Committed: queue is now empty (exactly-once)
        assert not tools.background.has_pending_deliveries
    finally:
        tools.close()


# ---- rollback & re-delivery (exactly once into persisted history) -----------


def test_failed_turn_requeues_background_notification_for_later_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a turn carrying a background notification fails, the notification is
    requeued and delivered exactly once on the next successful turn."""
    session, adapter, tools = _build_session(
        tmp_path,
        monkeypatch,
        [
            SnowError("model_request_failed", "boom"),
            _reply_step("handled after retry"),
        ],
    )
    notif = BackgroundNotification(
        command_id="bg-9",
        command="pytest -q",
        pid=99999,
        exit_code=0,
        stdout="all green\n",
        stderr="",
        timed_out=False,
        truncated=False,
        note=None,
        duration_ms=4200,
        seq=1,
    )

    async def run() -> tuple[list[Any], list[Any]]:
        # Deliver as initial notification on Turn 1 -> Turn 1 fails!
        t1 = [
            ev
            async for ev in session.run_turn(
                format_background_notification(notif),
                "k",
                initial_notifications=(notif,),
            )
        ]
        # Turn 2 pops the requeued notification and succeeds!
        assert tools.background.has_pending_deliveries
        requeued = tools.background.pop_next_delivery()
        assert requeued == notif
        t2 = [
            ev
            async for ev in session.run_turn(
                format_background_notification(requeued),
                "k",
                initial_notifications=(requeued,),
            )
        ]
        return t1, t2

    try:
        t1, t2 = asyncio.run(run())
        assert isinstance(t1[-1], TurnFailed)
        assert t1[-1].rolled_back_notifications == (notif,)
        assert isinstance(t2[-1], TurnFinished)
        assert not tools.background.has_pending_deliveries
        # Exactly one occurrence of bg-9 notification in committed history
        history_texts = [
            p.text for m in session.conversation_history for p in m.parts if isinstance(p, TextPart)
        ]
        assert sum(f"{BG_COMPLETED_HEADER_PREFIX}bg-9]" in t for t in history_texts) == 1
    finally:
        tools.close()


def test_subagent_background_notification_keeps_cjk_text() -> None:
    """A background subagent's formatted notification carries a Chinese reply
    as text, not as ``\\uXXXX`` escapes."""
    notification = SubagentNotification(
        run_id="run-7",
        role="general",
        status="completed",
        result={
            "ok": True,
            "data": {
                "role": "general",
                "run_id": "run-7",
                "status": "completed",
                "reply": "已完成：修复了重试逻辑，全部测试通过。",
            },
        },
    )
    text = format_background_notification(notification)
    assert text.startswith("[Background Subagent Completed: run-7]")
    assert "已完成：修复了重试逻辑，全部测试通过。" in text
    assert "\\u" not in text


# ---- ctrl+c scoping: kill only current turn's bg, keep earlier turn's bg ----


def test_cancel_terminates_only_current_turns_background_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turn 1 backgrounds cmd A and finishes. Turn 2 backgrounds cmd B then is
    cancelled: cmd B is terminated & reported on TurnCancelled, while cmd A
    stays alive and delivers its completion notification."""
    call_a = AdapterToolCall(
        call_id="c_a",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > a.pid; sleep 2.2; echo a-complete",
                "Set-Content -Encoding ascii a.pid $PID; Start-Sleep -Milliseconds 2200; echo a-complete",
            ),
            "timeout": 1,
        },
    )
    call_b = AdapterToolCall(
        call_id="c_b",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > b.pid; sleep 30 & echo $! > b_child.pid; wait",
                powershell_child("b_child.pid", "b.pid") + "$p.WaitForExit()",
            ),
            "timeout": 1,
        },
    )
    session, _adapter, tools = _build_session(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_a),
            _reply_step("turn 1 done while a runs"),
            _tool_step(call_b),
            _reply_step("never reached", delay=5.0),
        ],
    )

    async def run() -> tuple[list[Any], list[Any]]:
        ev1 = [ev async for ev in session.run_turn("start a", "k")]
        ev2: list[Any] = []
        async for ev in session.run_turn("start b", "k"):
            ev2.append(ev)
            if isinstance(ev, ToolCallFinished) and ev.call_id == "c_b":
                # Cancel Turn 2 right after cmd B hands off to background!
                session.cancel()
        return ev1, ev2

    try:
        ev1, ev2 = asyncio.run(run())
        assert isinstance(ev1[-1], TurnFinished)
        assert isinstance(ev2[-1], TurnCancelled)
        cancelled: TurnCancelled = ev2[-1]
        assert [item.command_id for item in cancelled.terminated_background] == ["bg-2"]
        # cmd B and its child are dead
        _assert_pid_gone(int(_wait_file(tmp_path / "b.pid")))
        _assert_pid_gone(int(_wait_file(tmp_path / "b_child.pid")))
        # cmd A from Turn 1 is STILL running and finishes normally!
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not tools.background.has_pending_deliveries:
            time.sleep(0.05)
        notif = tools.background.pop_next_delivery()
        assert notif is not None
        assert notif.command_id == "bg-1"
        assert notif.exit_code == 0
        assert "a-complete" in notif.stdout
    finally:
        tools.close()


# ---- session resume: orphaned background commands ---------------------------


def test_resumed_session_informs_model_that_prior_bg_commands_no_longer_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resuming a session whose persisted history contains an uncompleted
    backgrounded Bash command informs the model via primer + one-time notice."""
    persisted_history = (
        neutral_user_message("run tests"),
        NeutralMessage(
            "assistant",
            (
                ToolCallPart(
                    "call_1",
                    "Bash",
                    {"command": "pytest -q", "timeout": 30},
                    '{"command": "pytest -q", "timeout": 30}',
                ),
            ),
        ),
        NeutralMessage(
            "tool",
            (
                ToolResultPart(
                    "call_1",
                    "Bash",
                    json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "backgrounded": True,
                                "command_id": "bg-1",
                                "pid": 12345,
                                "status": "running",
                                "stdout": "collecting...",
                                "stderr": "",
                                "truncated": False,
                            },
                        }
                    ),
                ),
            ),
        ),
        NeutralMessage("assistant", (TextPart("Tests are running in bg-1."),)),
    )
    assert find_orphaned_background_commands(persisted_history) == (("bg-1", "pytest -q"),)

    session, adapter, tools = _build_session(
        tmp_path,
        monkeypatch,
        [_reply_step("understood, I will re-run if needed")],
        initial_history=persisted_history,
    )
    try:
        assert session.orphaned_background == (("bg-1", "pytest -q"),)
        # Primer already carries the warning while conversation_history stays clean
        assert len(session.conversation_history) == len(persisted_history)
        assert BG_ORPHANED_HEADER_PREFIX in session.history[0].parts[0].text
        assert "bg-1" in session.history[0].parts[0].text

        events = asyncio.run(_collect_turn(session, "what happened to the tests?"))
        assert isinstance(events[-1], TurnFinished)
        # The one-time notice was injected into the turn & persisted
        sent_texts = [
            p.text for m in adapter.requests[0] for p in m.parts if isinstance(p, TextPart)
        ]
        assert any(BG_ORPHANED_HEADER_PREFIX in t and "pytest -q" in t for t in sent_texts)
        assert session.orphaned_background == ()
        # A subsequent resume over the new persisted history finds zero orphaned commands
        assert find_orphaned_background_commands(session.conversation_history) == ()
    finally:
        tools.close()


async def _collect_turn(session: AgentSession, text: str) -> list[Any]:
    return [ev async for ev in session.run_turn(text, "k")]


# ---- agent run integration --------------------------------------------------


def test_agent_run_waits_for_background_and_returns_final_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``agent run`` waits for background Bash commands, feeds completion into a
    follow-up turn, returns the final turn's reply, and leaves no stray PIDs."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_dir))
    key_file = cfg_dir / "key.txt"
    key_file.write_text("sk-test\n", encoding="utf-8")
    models_yaml = cfg_dir / "models.yaml"
    models_yaml.write_text(
        f"""default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: {key_file}
""",
        encoding="utf-8",
    )
    ws = tmp_path / "ws"
    ws.mkdir()

    call_bg = AdapterToolCall(
        call_id="c_run_bg",
        name="Bash",
        arguments={
            "command": (
                shell_command(
                    "echo $$ > run.pid; sleep 1.4; sleep 30 & echo $! > late.txt; echo run-bg-ok",
                    "Set-Content -Encoding ascii run.pid $PID; Start-Sleep -Milliseconds 1400; "
                    + powershell_child("late.txt")
                    + "echo run-bg-ok",
                )
            ),
            "timeout": 1,
        },
    )
    adapter = _ScriptedAdapter(
        [
            _tool_step(call_bg),
            _reply_step("started in background"),
            _reply_step("final summary after bg completed"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)

    result = services.agent_run_task(
        "run slow check",
        str(models_yaml),
        None,
        str(ws),
    )
    assert result["reply"] == "final summary after bg completed"
    assert result["files"] == [
        {"path": "run.pid", "change": "created"},
        {"path": "late.txt", "change": "created"},
    ]
    turns = services.agent_sessions_show(result["session_id"])["turns"]
    assert [t["files"] for t in turns] == [[item] for item in result["files"]]
    assert len(adapter.requests) == 3
    third_req = "\n".join(
        p.text for m in adapter.requests[2] for p in m.parts if isinstance(p, TextPart)
    )
    assert "run-bg-ok" in third_req
    assert third_req.count("terminated remaining child processes") == 1
    _assert_pid_gone(int((ws / "late.txt").read_text()))
    _assert_pid_gone(int((ws / "run.pid").read_text().strip()))


@pytest.mark.parametrize("rewrite", [False, True])
def test_background_exit_does_not_repeat_files_reported_by_an_earlier_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rewrite: bool
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(28):
        (ws / f"{i}.md").write_text("before")
    # Keep the command alive until the foreground changes have been reported.
    command = shell_command(
        "while [ ! -f ../release ]; do sleep 0.02; done",
        "while (!(Test-Path ../release)) {Start-Sleep -Milliseconds 20}",
    )
    if rewrite:
        command += shell_command(
            "; printf before > 0.md; printf late > new.md",
            "; Set-Content -NoNewline -Encoding ascii 0.md before"
            "; Set-Content -NoNewline -Encoding ascii new.md late",
        )
    session, _, tools = _build_session(
        ws,
        monkeypatch,
        [
            _tool_step(AdapterToolCall("bg", "Bash", {"command": command, "background": True})),
            _tool_step(
                AdapterToolCall(
                    "fg",
                    "Bash",
                    {
                        "command": shell_command(
                            'for file in *.md; do printf after > "$file"; done',
                            "Get-ChildItem -Filter *.md | ForEach-Object {"
                            " Set-Content -NoNewline -Encoding ascii $_.FullName after }",
                        ),
                    },
                )
            ),
            _tool_step(
                AdapterToolCall("write", "Write", {"file_path": "new.md", "content": "new"})
            ),
            _reply_step("edited"),
            _reply_step("check finished"),
            _tool_step(AdapterToolCall("check", "Bash", {"command": "ls"})),
            _reply_step("checked"),
        ],
    )

    async def run() -> None:
        completed = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_event(kind: str, payload: Any) -> None:
            if kind == "completed":
                loop.call_soon_threadsafe(completed.set)

        tools.background.subscribe(on_event)
        first = await _collect_turn(session, "edit while checking")
        assert set(first[-1].files) == {
            *(FileChange(f"{i}.md", "modified") for i in range(28)),
            FileChange("new.md", "created"),
        }
        (tmp_path / "release").touch()
        await asyncio.wait_for(completed.wait(), timeout=5)
        notification = tools.background.pop_next_delivery()
        assert notification.exit_code == 0
        second = [
            event
            async for event in session.run_turn(
                format_background_notification(notification),
                "k",
                initial_notifications=(notification,),
            )
        ]
        assert isinstance(second[-1], TurnFinished)
        assert set(second[-1].files) == (
            {FileChange("0.md", "modified"), FileChange("new.md", "modified")} if rewrite else set()
        )
        assert (await _collect_turn(session, "check again"))[-1].files == ()

    try:
        asyncio.run(run())
    finally:
        tools.close()


def test_backgrounded_command_with_clipped_result_still_reports_late_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backgrounded Bash call whose result the loop clipped (``data`` is plain
    text, not an object) is still observed around its process group: the
    foreground part lands in the turn that started it, the writes after the exit
    in the turn that receives the completion."""
    call_bg = AdapterToolCall(
        call_id="c_bg",
        name="Bash",
        arguments={
            "command": (
                shell_command(
                    "head -c 70000 /dev/zero | tr '\\0' x; echo $$ > run.pid; "
                    "sleep 1.4; echo ready > late.txt; echo run-bg-ok",
                    "[Console]::Write('x'*70000); Set-Content -Encoding ascii run.pid $PID; Start-Sleep -Milliseconds 1400; Set-Content -Encoding ascii late.txt ready; echo run-bg-ok",
                )
            ),
            "background": True,
        },
    )
    adapter = _ScriptedAdapter(
        [
            _tool_step(call_bg),
            _reply_step("started in background"),
            _reply_step("late.txt is ready"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)
    # Bash keeps its own envelope at 60 KiB, under the loop's default 64 KiB
    # bound: only a smaller bound makes the loop clip the result to plain text.
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(ENTRY, tools, limits=LoopLimits(max_tool_result_bytes=500))

    async def run() -> tuple[list[Any], list[Any], BackgroundNotification]:
        first = await _collect_turn(session, "run noisy check")
        assert await session.background.wait_for_change(timeout=5)
        notification = tools.background.pop_next_delivery()
        second = [
            ev
            async for ev in session.run_turn(
                format_background_notification(notification),
                "k",
                initial_notifications=(notification,),
            )
        ]
        return first, second, notification

    try:
        first, second, notification = asyncio.run(run())
        assert isinstance(first[-1], TurnFinished) and isinstance(second[-1], TurnFinished)
        assert notification.exit_code == 0 and "run-bg-ok" in notification.stdout
        # The premise: the loop clipped the oversized result, so ``data`` is text.
        clipped = json.loads(
            next(
                part.content
                for message in adapter.requests[1]
                for part in message.parts
                if isinstance(part, ToolResultPart)
            )
        )
        assert clipped["truncated"] is True and isinstance(clipped["data"], str)
        assert first[-1].files == (FileChange("run.pid", "created"),)
        assert second[-1].files == (FileChange("late.txt", "created"),)
        _assert_pid_gone(int((tmp_path / "run.pid").read_text().strip()))
    finally:
        tools.close()


# ---- Goal loop integration --------------------------------------------------


def test_goal_waits_for_worker_background_before_verification_and_keeps_check_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker leaving a background command delays checks until the command finishes
    and is delivered; meanwhile deterministic ``--check`` keeps hard timeout."""
    call_bg = AdapterToolCall(
        call_id="c_goal_bg",
        name="Bash",
        arguments={
            "command": shell_command(
                "sleep 1.4; echo done > artifact.txt",
                "Start-Sleep -Milliseconds 1400; Set-Content -Encoding ascii artifact.txt done",
            ),
            "timeout": 1,
        },
    )
    session, _adapter, tools = _build_session(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_bg),
            _reply_step("launched background build"),
            _reply_step("artifact.txt is ready"),
        ],
    )
    machine = GoalStateMachine(
        objective="create artifact.txt",
        criteria=GoalCriteria(checks=("test -f artifact.txt",), reviewer=False),
        budget=GoalBudget(max_rounds=2, check_timeout_seconds=5),
    )
    machine.start()
    runner = GoalRunner(
        machine=machine,
        worker_session=session,
        worker_api_key="k",
        workspace_root=tmp_path,
        reviewer_factory=None,
    )

    async def run() -> list[Any]:
        return [ev async for ev in runner.run("round")]

    try:
        events = asyncio.run(run())
        assert machine.status == "achieved"
        # Check started ONLY AFTER the follow-up worker turn finished
        worker_finishes = [
            idx
            for idx, ev in enumerate(events)
            if isinstance(ev, GoalWorkerEvent) and isinstance(ev.event, TurnFinished)
        ]
        check_starts = [idx for idx, ev in enumerate(events) if isinstance(ev, GoalCheckStarted)]
        assert len(worker_finishes) == 2
        assert len(check_starts) == 1
        assert check_starts[0] > worker_finishes[-1]
        check_results = [ev for ev in events if isinstance(ev, GoalCheckFinished)]
        assert check_results[0].outcome.passed is True
    finally:
        tools.close()


def test_goal_check_still_hard_terminates_on_check_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Goal ``--check`` commands still fail and kill their process group on ``--check-timeout``."""
    session, _adapter, tools = _build_session(tmp_path, monkeypatch, [_reply_step("round 1 done")])
    machine = GoalStateMachine(
        objective="verify check timeout",
        criteria=GoalCriteria(
            checks=(
                shell_command(
                    "sleep 30 & echo $! > chk.pid; wait",
                    powershell_child("chk.pid") + "$p.WaitForExit()",
                ),
            ),
            reviewer=False,
        ),
        budget=GoalBudget(max_rounds=1, check_timeout_seconds=1),
    )
    machine.start()
    runner = GoalRunner(
        machine=machine,
        worker_session=session,
        worker_api_key="k",
        workspace_root=tmp_path,
        reviewer_factory=None,
    )

    async def run() -> list[Any]:
        return [ev async for ev in runner.run("round")]

    try:
        events = asyncio.run(run())
        check_results = [ev for ev in events if isinstance(ev, GoalCheckFinished)]
        assert len(check_results) == 1
        assert check_results[0].outcome.timed_out is True
        assert check_results[0].outcome.passed is False
        _assert_pid_gone(int(_wait_file(tmp_path / "chk.pid")))
    finally:
        tools.close()
