"""TUI tests for background Bash rows, status indicators, live strip and ``/bg`` UI."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from rich.text import Text
from textual.app import App
from textual.widgets import OptionList, Static

from _agent_tui_harness import (
    assert_inline_card,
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
from snow_agent.entrypoints.agent_tui.background_ui import (
    BackgroundProcessScreen,
    format_bg_strip,
)
from snow_agent.entrypoints.agent_tui.chat_app import AgentTuiApp
from snow_agent.entrypoints.agent_tui.status import STATUS_TICK_SECONDS, activity_status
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
    assert any("⟳ Bash pytest -q · backgrounded [bg-1] · 30.0s" in ln for ln in lines)
    assert any("╰─ running suite A" in ln for ln in lines)
    assert any("✓ Bash [bg-1] pytest -q · exit 0 · truncated · 1m 2s" in ln for ln in lines)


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
    assert any("● Bash [bg-2] make build · exit 2 · 45.2s" in ln for ln in rec_detail.lines)
    assert any("id: bg-2 (pid 5555)" in ln for ln in rec_detail.lines)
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
        assert "⊘ Bash [bg-4] make test · timed out · 45.2s" in rec_final.text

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
    assert "⊘ Bash [bg-3] sleep 99 · cancelled · 2.0s" in rec_final.text


def test_bg_badge_states_a_non_zero_exit_like_the_transcript_does() -> None:
    """/bg and the transcript row of one command tell the same story: a non-zero exit
    is an outcome, and only the time limit is pointed out."""
    from snow_agent.entrypoints.agent_tui.background_ui import _status_badge

    def info(status: str, exit_code: int | None) -> BackgroundCommandInfo:
        return BackgroundCommandInfo(
            command_id="bg-1",
            command="make build",
            pid=4242,
            status=status,
            started_at=0.0,
            backgrounded_at=1.0,
            ended_at=2.0,
            foreground_wait_seconds=1,
            hard_timeout_seconds=86400,
            exit_code=exit_code,
            duration_ms=1000,
        )

    assert _status_badge(info("finished", 2)) == ("●", "exit 2", "tool")
    assert _status_badge(info("finished", 0)) == ("✓", "exit 0", "success")
    assert _status_badge(info("timed_out", -15)) == ("⊘", "timed out", "warning")
    # A running command shows the caller's spinner frame; the static icon only
    # where nothing animates (the ``/bg list`` snapshot).
    assert _status_badge(info("running", None)) == ("⟳", "running", "warning")
    assert _status_badge(info("running", None), frame="⠙") == ("⠙", "running", "warning")


def test_bg_modal_rows_keep_status_and_elapsed_readable_at_narrow_widths() -> None:
    """Every command row keeps its full status and elapsed time at 80 columns
    and below, shrinking only the command text, including after live refreshes."""

    def make_info(
        command_id: str,
        command: str,
        status: Any,
        *,
        elapsed_seconds: float = 0.0,
        duration_ms: int | None = None,
        exit_code: int | None = None,
        timed_out: bool = False,
    ) -> BackgroundCommandInfo:
        now = time.monotonic()
        return BackgroundCommandInfo(
            command_id=command_id,
            command=command,
            pid=4000,
            status=status,
            started_at=now - elapsed_seconds,
            backgrounded_at=now - elapsed_seconds + 1.0,
            ended_at=None if status == "running" else now,
            foreground_wait_seconds=1,
            hard_timeout_seconds=86400,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=duration_ms,
        )

    commands = [
        make_info("bg-1", "sh job.sh A 中文命令很长的后台任务", "running", elapsed_seconds=125.0),
        make_info("bg-2", "sh job.sh B", "finished", duration_ms=20000, exit_code=0),
        make_info("bg-3", "make build", "stopped", duration_ms=45200),
        make_info(
            "bg-4", "make test", "timed_out", duration_ms=62000, exit_code=-15, timed_out=True
        ),
        make_info("bg-5", "sleep 30", "cancelled", duration_ms=900),
        make_info("bg-6", "false", "finished", duration_ms=1000, exit_code=2),
        make_info("bg-7", "missing-command", "finished", duration_ms=1500, exit_code=127),
    ]
    expected = [
        ("running", "2:05"),
        ("exit 0", "20.0s"),
        ("stopped", "45.2s"),
        ("timed out", "1m 2s"),
        ("cancelled", "900ms"),
        ("exit 2", "1.0s"),
        ("exit 127", "1.5s"),
    ]

    class _Source:
        def __init__(self, items: list[BackgroundCommandInfo]) -> None:
            self.items = items

        def all_background_commands(self, *, include_output: bool = False) -> tuple[Any, ...]:
            del include_output
            return tuple(self.items)

        def get_background_command(
            self, command_id: str, *, include_output: bool = True
        ) -> BackgroundCommandInfo | None:
            del include_output
            return next((item for item in self.items if item.command_id == command_id), None)

    class _Host(App[None]):
        pass

    async def check_rows(host: _Host, pilot: Any) -> None:
        screen = host.screen
        picker = screen.query_one(OptionList)
        width = picker.scrollable_content_region.width
        assert width > 0
        prompts: list[str] = []
        for index, (label, elapsed) in enumerate(expected):
            prompt = picker.get_option_at_index(index).prompt
            plain = prompt.plain if isinstance(prompt, Text) else str(prompt)
            prompts.append(plain)
            assert "\n" not in plain
            assert cell_len(plain) <= width
            assert label in plain
            assert elapsed in plain
        joined = "\n".join(prompts)
        assert "…  0…" not in joined
        assert "…  2…" not in joined

    async def scenario() -> None:
        source = _Source(list(commands))
        host = _Host()
        async with host.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            host.push_screen(BackgroundProcessScreen(source, lambda: None))
            await wait_until(lambda: isinstance(host.screen, BackgroundProcessScreen), pilot)
            await pilot.pause()
            await wait_until(
                lambda: host.screen.query_one(OptionList).option_count == len(commands),
                pilot,
            )
            await check_rows(host, pilot)

            # The running row and the preview header turn with the spinner;
            # the rows of finished commands keep their fixed icons.
            screen = host.screen
            screen._clock = lambda: 0.0
            screen._refresh_live()
            await pilot.pause()
            picker = screen.query_one(OptionList)
            preview = screen.query_one("#bg-preview", Static)

            def shown(renderable: Any) -> str:
                return renderable.plain if isinstance(renderable, Text) else str(renderable)

            # The highlighted row carries its ``❯`` marker ahead of the icon.
            assert "⠋ bg-1" in shown(picker.get_option_at_index(0).prompt)
            assert shown(preview.content).startswith("⠋ bg-1")
            screen._clock = lambda: STATUS_TICK_SECONDS
            screen._spin()
            await pilot.pause()
            assert "⠙ bg-1" in shown(picker.get_option_at_index(0).prompt)
            assert shown(preview.content).startswith("⠙ bg-1")
            assert "✓ bg-2" in shown(picker.get_option_at_index(1).prompt)
            assert "● bg-6" in shown(picker.get_option_at_index(5).prompt)
            assert "running" in shown(picker.get_option_at_index(0).prompt)

            for width in (60, 44, 80):
                await pilot.resize_terminal(width, 24)
                await pilot.pause()
                await check_rows(host, pilot)

            # A running command's elapsed clock changes on refresh; the row
            # still shows the new value and status in full.
            running = source.items[0]
            source.items[0] = replace(running, started_at=time.monotonic() - 130.0)
            host.screen._refresh_live()
            await pilot.pause()
            picker = host.screen.query_one(OptionList)
            prompt = picker.get_option_at_index(0).prompt
            first_row = prompt.plain if isinstance(prompt, Text) else str(prompt)
            assert "running" in first_row
            assert "2:10" in first_row
            assert cell_len(first_row) <= picker.scrollable_content_region.width

            source.items[0] = replace(running, stdout="log line\n" * 20 + "latest")
            host.screen._refresh_live()
            await pilot.resize_terminal(44, 12)
            await pilot.pause()
            preview = host.screen.query_one("#bg-preview", Static)
            hint = host.screen.query_one(".card-hint")
            assert "latest" in str(preview.content)
            assert picker.size.height > 0
            assert picker.region.bottom <= preview.region.y
            assert preview.region.bottom <= hint.region.y < hint.region.bottom <= 12

    asyncio.run(scenario())


# ---- status line & live strip formatting ------------------------------------


def test_status_line_shows_background_count_while_idle_and_busy() -> None:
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
    assert "⟳ 2 bg" in idle_text
    assert "/bg" in idle_text

    chat.turn_running = True
    chat.current_tool = "Read"
    busy_text, busy_cls = activity_status(chat, 80, None)  # type: ignore[arg-type]
    assert busy_cls == "status-busy"
    assert "running…" in busy_text
    assert "⟳ 2 bg" in busy_text
    assert "ctrl+c stop" in busy_text

    info = BackgroundCommandInfo(
        command_id="bg-1",
        command="pytest tests/",
        pid=1234,
        status="running",
        started_at=time.monotonic() - 12.0,
        backgrounded_at=time.monotonic() - 2.0,
        ended_at=None,
        foreground_wait_seconds=10,
        hard_timeout_seconds=86400,
    )
    strip = format_bg_strip((info,), width=80, frame="⠋")
    assert strip is not None
    assert "bg-1" in strip.plain
    assert "pytest tests/" in strip.plain
    assert "/bg" in strip.plain


# ---- live TUI app: idle auto-notify, /bg modal & stop, /new cleanup ---------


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


def test_tui_background_handoff_status_strip_bg_modal_and_auto_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end headless TUI test:
    1. Turn 1 hands off Bash to background -> status shows ``⟳ 1 bg``, ``#bg-view`` visible.
    2. While running & idle, ``/bg`` opens the interactive modal with live preview,
       and ``enter`` prints the snapshot to transcript.
    3. Command finishes -> completion row appended, new turn auto-starts and replies,
       status drops ``⟳ 1 bg`` and ``#bg-view`` hides.
    """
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
            _reply_step("running in bg-1"),
            _reply_step("bg-1 finished cleanly"),
        ],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "start slow cmd")
            await press_enter_and_finish(app, pilot)

            # Idle while bg-1 is still running: status bar & #bg-view show it!
            assert app._chat.background_running_count == 1
            assert "⟳ 1 bg" in str(app.query_one("#status", Static).content)
            bg_view = app.query_one("#bg-view", Static)
            assert bg_view.display is True
            assert "bg-1" in str(bg_view.content)
            assert "backgrounded [bg-1]" in transcript(app)

            # Open /bg interactive modal while running!
            await type_text(pilot, "/bg")
            await pilot.press("enter")
            await wait_until(lambda: isinstance(app.screen, BackgroundProcessScreen), pilot)
            assert_inline_card(app.screen)
            preview_text = str(app.screen.query_one("#bg-preview", Static).content)
            assert "bg-1" in preview_text
            assert "live-line-1" in preview_text

            # Enter dismisses modal and prints full snapshot to transcript
            await pilot.press("enter")
            await wait_until(lambda: not isinstance(app.screen, BackgroundProcessScreen), pilot)
            assert "Background bg-1" in transcript(app)

            # Wait for bg-1 to complete and auto-trigger the notification turn!
            await wait_until(
                lambda: "bg-1 finished cleanly" in transcript(app) and not app.turn_running,
                pilot,
                timeout=8.0,
            )
            assert app._chat.background_running_count == 0
            assert "⟳" not in str(app.query_one("#status", Static).content)
            assert app.query_one("#bg-view", Static).display is False
            assert "✓ Bash [bg-1]" in transcript(app)
            assert len(adapter.requests) == 3

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_tui_bg_modal_stop_key_and_new_session_terminate_background_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pressing ``k`` inside ``/bg`` stops the running command; ``/new`` terminates
    any remaining running background commands leaving zero live PIDs."""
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
    call_2 = AdapterToolCall(
        call_id="c2",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > p2.pid; sleep 30",
                "Set-Content -Encoding ascii p2.pid $PID; sleep 30",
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
            _reply_step("p1 was stopped"),
            _tool_step(call_2),
            _reply_step("started p2"),
        ],
    )
    ws = tmp_path / "ws"

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "start p1")
            await press_enter_and_finish(app, pilot)
            p1 = int(_wait_file(ws / "p1.pid"))
            assert app._chat.background_running_count == 1

            # Open /bg modal and press 'k' to stop bg-1!
            await type_text(pilot, "/bg")
            await pilot.press("enter")
            await wait_until(lambda: isinstance(app.screen, BackgroundProcessScreen), pilot)
            await pilot.press("k")
            await wait_until(
                lambda: app._chat.background_running_count == 0,
                pilot,
                timeout=5.0,
            )
            _assert_pid_gone(p1)
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, BackgroundProcessScreen), pilot)
            # Auto-delivered stop notification turn finishes
            await wait_until(
                lambda: "p1 was stopped" in transcript(app) and not app.turn_running,
                pilot,
                timeout=5.0,
            )

            # Start p2 and then run /new -> p2 must be terminated!
            await type_text(pilot, "start p2")
            await press_enter_and_finish(app, pilot)
            p2 = int(_wait_file(ws / "p2.pid"))
            assert app._chat.background_running_count == 1

            await type_text(pilot, "/new")
            await pilot.press("enter")
            await wait_until(lambda: app._chat.background_running_count == 0, pilot, timeout=5.0)
            _assert_pid_gone(p2)

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_tui_bg_subcommands_list_show_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_bg = AdapterToolCall(
        call_id="c1",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > sub.pid; echo hello-sub; sleep 30",
                "Set-Content -Encoding ascii sub.pid $PID; echo hello-sub; sleep 30",
            ),
            "timeout": 1,
        },
    )
    app, _adapter, tools = _make_real_tui_app(
        tmp_path,
        monkeypatch,
        [
            _tool_step(call_bg),
            _reply_step("sub started"),
            _reply_step("acknowledged stop"),
        ],
    )
    ws = tmp_path / "ws"

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await type_text(pilot, "launch")
            await press_enter_and_finish(app, pilot)
            pid = int(_wait_file(ws / "sub.pid"))

            await type_text(pilot, "/bg list")
            await pilot.press("enter")
            await wait_until(lambda: "Background commands · 1 running" in transcript(app), pilot)

            await type_text(pilot, "/bg show bg-1")
            await pilot.press("enter")
            await wait_until(lambda: "hello-sub" in transcript(app), pilot)

            await type_text(pilot, "/bg stop bg-1")
            await pilot.press("enter")
            await wait_until(lambda: app._chat.background_running_count == 0, pilot, timeout=5.0)
            _assert_pid_gone(pid)
            assert "Stopped background command bg-1." in transcript(app)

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
                lambda: app._chat.background_running_count == 1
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
            assert "✓ Bash [bg-1]" in transcript(app)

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
