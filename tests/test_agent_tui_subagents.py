"""TUI & runtime tests for Subagent task timing, live loading strip and status bar."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from _agent_tui_harness import make_entries, transcript, type_text, wait_until
from snow_agent.core import agent_loop
from snow_agent.core.agent_background import SubagentInfo
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_notify import ChatNotifications
from snow_agent.core.agent_runtime import (
    RuntimeSnapshot,
    TurnEnded,
    TurnEventObserved,
)
from snow_agent.core.chat_wire import pack, unpack
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextDelta,
    TextPart,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
)
from snow_agent.entrypoints.agent_tui.background_ui import format_subagent_strip
from snow_agent.entrypoints.agent_tui.chat_app import AgentTuiApp
from snow_agent.entrypoints.agent_tui.session import ChatSession
from snow_agent.entrypoints.agent_tui.status import activity_status


def _install_script(monkeypatch: pytest.MonkeyPatch, script: Any) -> None:
    class Adapter:
        def __init__(self, entry: Any, session_id: str | None = None) -> None:
            self.entry = entry

        async def stream(
            self,
            history: list[NeutralMessage],
            schemas: list[dict[str, Any]],
            key: str,
            *,
            thinking: Any = None,
        ):
            response = await script(self.entry, tuple(history), schemas, key, thinking)
            if isinstance(response, str):
                yield TextDelta(response)
                parts = (TextPart(response),)
            else:
                calls = tuple(response)
                for call in calls:
                    yield call
                parts = tuple(
                    ToolCallPart(c.call_id, c.name, c.arguments, json.dumps(c.arguments))
                    for c in calls
                )
            yield AssistantDone(NeutralMessage("assistant", parts))
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", Adapter)


def _paired_results(history: tuple[NeutralMessage, ...]) -> dict[str, dict[str, Any]]:
    return {
        part.call_id: json.loads(part.content)
        for message in history
        for part in message.parts
        if isinstance(part, ToolResultPart)
    }


def _widget_text(widget: Any) -> str:
    content = getattr(widget, "content", "")
    return content.plain if hasattr(content, "plain") else str(content)


def test_subagent_strip_shows_only_spinner_id_title_and_elapsed() -> None:
    now = time.monotonic()
    items = (
        SubagentInfo("sub-uuid-1", "sub-1", "general", "主仓库 bug 验证", now - 42.0),
        SubagentInfo("sub-uuid-2", "sub-2", "explore", "提案仓库归档", now - 5.0),
    )
    rendered = format_subagent_strip(items, width=80, frame_index=0)
    assert rendered is not None
    lines = rendered.plain.splitlines()
    assert len(lines) == 2
    assert "sub-1" in lines[0] and "主仓库 bug 验证" in lines[0] and "0:42" in lines[0]
    assert "sub-2" in lines[1] and "提案仓库归档" in lines[1] and "0:05" in lines[1]
    # Minimal info density: role names and /bg hints stay out of the live strip.
    assert "general" not in lines[0]
    assert "explore" not in lines[1]
    assert "/bg" not in rendered.plain


def test_parallel_background_subagents_single_total_time_live_strip_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = make_entries(tmp_path)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    gates = {
        "repo-main": asyncio.Event(),
        "repo-prop": asyncio.Event(),
        "repo-video": asyncio.Event(),
    }
    started_events = {name: asyncio.Event() for name in gates}

    async def script(
        _entry: Any, history: tuple[NeutralMessage, ...], schemas: list[dict[str, Any]], *_rest: Any
    ) -> Any:
        if "Subagent" not in {s["name"] for s in schemas}:
            task = next(m["content"] for m in reversed(history) if m.role == "user")
            for key, gate in gates.items():
                if key in task:
                    started_events[key].set()
                    await gate.wait()
                    return f"{key} finished"
            return "child done"

        latest = history[-1]
        if latest.role == "user" and not _paired_results(history):
            return [
                ToolCall(
                    "c1",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "主仓库 bug 验证",
                        "task": "process repo-main",
                        "background": True,
                    },
                ),
                ToolCall(
                    "c2",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "提案仓库归档",
                        "task": "process repo-prop",
                        "background": True,
                    },
                ),
                ToolCall(
                    "c3",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "视频仓库提交",
                        "task": "process repo-video",
                        "background": True,
                    },
                ),
            ]
        if latest.role == "tool":
            return "已派出 3 个 subagent 并行处理。"
        completed_count = sum(
            "[Background Subagent Completed:" in m["content"]
            for m in history
            if m.role == "user"
        )
        if completed_count == 1:
            return "视频仓库已完成，继续等待另外两个。"
        if completed_count == 2:
            return "主仓库已完成，继续等待提案仓库。"
        return "三个仓库均已处理完成。"

    _install_script(monkeypatch, script)

    async def scenario() -> None:
        app = AgentTuiApp(entries=(first, second), entry=first, tools=tools)
        ended_flags: list[bool] = []
        notify_tracker = ChatNotifications()
        notified_replies: list[str] = []

        def observer(event: Any) -> None:
            if isinstance(event, TurnEnded):
                ended_flags.append(event.task_settled)
            if notify_tracker.observe(event, goal_running=False):
                notified_replies.append(event.reply)

        unsub = app._chat.runtime.subscribe(observer)
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                await type_text(pilot, "帮我处理 3 个仓库")
                await pilot.press("enter")

                # Wait until Turn 1 finishes while all 3 subagents remain running.
                await wait_until(
                    lambda: (
                        "已派出 3 个 subagent" in transcript(app)
                        and not app.turn_running
                        and app._chat.waiting_for_subagents
                    ),
                    pilot,
                    timeout=5.0,
                )
                for ev in started_events.values():
                    await asyncio.wait_for(ev.wait(), 2.0)
                await pilot.pause()

                # 1. Dispatch rows use ⟳ (not ✓), include [sub-N] and title, and no Total time yet.
                mid_text = transcript(app)
                assert "Total time:" not in mid_text
                assert "⟳ Subagent [sub-1] general · 主仓库 bug 验证 · started" in mid_text
                assert "⟳ Subagent [sub-2] general · 提案仓库归档 · started" in mid_text
                assert "⟳ Subagent [sub-3] general · 视频仓库提交 · started" in mid_text

                # 2. Live strip above composer shows all 3 running subagents minimally.
                assert app._bg_view.display is True
                strip_text = _widget_text(app._bg_view)
                assert "sub-1" in strip_text and "主仓库 bug 验证" in strip_text
                assert "sub-2" in strip_text and "提案仓库归档" in strip_text
                assert "sub-3" in strip_text and "视频仓库提交" in strip_text
                assert "general" not in strip_text

                # 3. Bottom status bar stays busy with spinner, continuous timer and waiting label.
                assert app._status_widget.display is True
                assert app._status_class == "status-busy"
                status_text = _widget_text(app._status_widget)
                assert "waiting for 3 subagents" in status_text
                assert "ctrl+c stop" in status_text
                first_active_since = app._active_since
                assert first_active_since is not None
                assert notified_replies == []

                # 4. Complete subagent #3 -> Turn 2 intermediate reply, still NO Total time.
                gates["repo-video"].set()
                await wait_until(
                    lambda: (
                        "视频仓库已完成" in transcript(app)
                        and not app.turn_running
                        and len(app._chat.running_subagents) == 2
                    ),
                    pilot,
                    timeout=5.0,
                )
                await pilot.pause()
                after_one = transcript(app)
                assert "Total time:" not in after_one
                assert "✓ Subagent [sub-3] general · 视频仓库提交 · completed · " in after_one
                assert app._active_since == pytest.approx(first_active_since)
                strip_after_one = _widget_text(app._bg_view)
                assert "sub-3" not in strip_after_one
                assert "sub-1" in strip_after_one and "sub-2" in strip_after_one
                assert "waiting for 2 subagents" in _widget_text(app._status_widget)
                assert notified_replies == []

                # 5. Complete subagent #1 and #2 -> final summary and ONE Total time.
                gates["repo-main"].set()
                await wait_until(
                    lambda: "主仓库已完成" in transcript(app) and not app.turn_running,
                    pilot,
                    timeout=5.0,
                )
                assert "Total time:" not in transcript(app)
                assert "waiting for 1 subagent" in _widget_text(app._status_widget)

                gates["repo-prop"].set()
                await wait_until(
                    lambda: (
                        "三个仓库均已处理完成。" in transcript(app)
                        and not app.turn_running
                        and not app._chat.waiting_for_subagents
                    ),
                    pilot,
                    timeout=5.0,
                )
                await pilot.pause()

                final_text = transcript(app)
                total_lines = [
                    line for line in final_text.splitlines() if line.startswith("Total time:")
                ]
                assert len(total_lines) == 1
                assert "✓ Subagent [sub-1] general · 主仓库 bug 验证 · completed · " in final_text
                assert "✓ Subagent [sub-2] general · 提案仓库归档 · completed · " in final_text
                assert app._bg_view.display is False
                assert app._status_widget.display is False
                assert app._active_since is None
                # Desktop notification fired exactly once, on the final converged reply.
                assert ended_flags == [False, False, False, True]
                assert notified_replies == ["三个仓库均已处理完成。"]
        finally:
            unsub()

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_idle_ctrl_c_cancels_running_subagents_and_settles_total_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = make_entries(tmp_path)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    child_started = asyncio.Event()

    async def script(
        _entry: Any, history: tuple[NeutralMessage, ...], schemas: list[dict[str, Any]], *_rest: Any
    ) -> Any:
        if "Subagent" not in {s["name"] for s in schemas}:
            child_started.set()
            await asyncio.Event().wait()
        if history[-1].role == "user" and not _paired_results(history):
            return [
                ToolCall(
                    "c1",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "长时间子任务",
                        "task": "wait forever",
                        "background": True,
                    },
                )
            ]
        return "已派发子任务。"

    _install_script(monkeypatch, script)

    async def scenario() -> None:
        app = AgentTuiApp(entries=(first, second), entry=first, tools=tools)
        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()
            await type_text(pilot, "启动子任务")
            await pilot.press("enter")

            await wait_until(
                lambda: (
                    "已派发子任务。" in transcript(app)
                    and not app.turn_running
                    and app._chat.waiting_for_subagents
                ),
                pilot,
                timeout=5.0,
            )
            await asyncio.wait_for(child_started.wait(), 2.0)
            assert "Total time:" not in transcript(app)

            await pilot.press("ctrl+c")
            await wait_until(
                lambda: (
                    not app._chat.has_running_subagents
                    and not app._chat.waiting_for_subagents
                    and "Total time:" in transcript(app)
                ),
                pilot,
                timeout=5.0,
            )
            await pilot.pause()

            text = transcript(app)
            assert "⊘ Subagent [sub-1] general · 长时间子任务 · cancelled · " in text
            total_lines = [line for line in text.splitlines() if line.startswith("Total time:")]
            assert len(total_lines) == 1
            assert app._bg_view.display is False

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_failed_subagent_renders_duration_and_keeps_single_task_total_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = make_entries(tmp_path)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    release_fail = asyncio.Event()
    release_ok = asyncio.Event()

    async def script(
        _entry: Any, history: tuple[NeutralMessage, ...], schemas: list[dict[str, Any]], *_rest: Any
    ) -> Any:
        if "Subagent" not in {s["name"] for s in schemas}:
            task = next(m["content"] for m in reversed(history) if m.role == "user")
            if "fail-me" in task:
                await release_fail.wait()
                raise SnowError("fixture_boom", "simulated child error")
            await release_ok.wait()
            return "ok child"
        if history[-1].role == "user" and not _paired_results(history):
            return [
                ToolCall(
                    "c1",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "失败分支",
                        "task": "fail-me",
                        "background": True,
                    },
                ),
                ToolCall(
                    "c2",
                    "Subagent",
                    {
                        "role": "general",
                        "title": "正常分支",
                        "task": "ok-me",
                        "background": True,
                    },
                ),
            ]
        if history[-1].role == "tool":
            return "已派出两个子任务。"
        done = sum(
            "[Background Subagent Completed:" in m["content"]
            for m in history
            if m.role == "user"
        )
        return "一个失败，等待另一个。" if done == 1 else "全部收口汇报完毕。"

    _install_script(monkeypatch, script)

    async def scenario() -> None:
        app = AgentTuiApp(entries=(first, second), entry=first, tools=tools)
        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()
            await type_text(pilot, "跑两个子任务")
            await pilot.press("enter")
            await wait_until(
                lambda: not app.turn_running and app._chat.waiting_for_subagents,
                pilot,
                timeout=5.0,
            )
            release_fail.set()
            await wait_until(
                lambda: "一个失败，等待另一个。" in transcript(app) and not app.turn_running,
                pilot,
                timeout=5.0,
            )
            assert "Total time:" not in transcript(app)
            assert "● Subagent [sub-1] general · 失败分支 · failed · " in transcript(app)

            release_ok.set()
            await wait_until(
                lambda: (
                    "全部收口汇报完毕。" in transcript(app)
                    and not app.turn_running
                    and not app._chat.waiting_for_subagents
                ),
                pilot,
                timeout=5.0,
            )
            text = transcript(app)
            assert "✓ Subagent [sub-2] general · 正常分支 · completed · " in text
            assert len([line for line in text.splitlines() if line.startswith("Total time:")]) == 1

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_wire_protocol_and_reattach_preserve_waiting_subagents_and_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = make_entries(tmp_path)
    sub = SubagentInfo("sub-abc", "sub-1", "general", "归档提案", time.monotonic() - 25.0)
    snap = RuntimeSnapshot(
        session_id="s-1",
        cwd=tmp_path,
        entry=first,
        thinking=None,
        has_running_subagents=True,
        running_subagents=(sub,),
        waiting_for_subagents=True,
    )
    restored = unpack(pack(snap))
    assert restored.waiting_for_subagents is True
    assert restored.running_subagents == (sub,)

    ev = unpack(
        pack(TurnEventObserved("s-1", 1, TurnFinished("mid", ()), first.id, task_settled=False))
    )
    assert ev.task_settled is False
    ended = unpack(pack(TurnEnded("s-1", 1, "finished", "user", task_settled=False)))
    assert ended.task_settled is False

    # Reattaching while waiting for subagents restores the continuous timer and strip.
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")

    async def scenario() -> None:
        app = AgentTuiApp(entries=(first, second), entry=first, tools=tools)
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            monkeypatch.setattr(ChatSession, "waiting_for_subagents", property(lambda _s: True))
            monkeypatch.setattr(ChatSession, "running_subagents", property(lambda _s: (sub,)))
            monkeypatch.setattr(ChatSession, "turn_elapsed", property(lambda _s: 75.2))
            app._active_since = None
            app._update_status()
            status_text = _widget_text(app._status_widget)
            assert app._status_class == "status-busy"
            assert "1:15" in status_text
            assert "waiting for 1 subagent" in status_text
            assert app._bg_view.display is True
            assert "sub-1" in _widget_text(app._bg_view)
            assert "归档提案" in _widget_text(app._bg_view)

    try:
        asyncio.run(scenario())
    finally:
        tools.close()


def test_background_bash_alone_still_settles_total_time_and_coexists_in_status(
    tmp_path: Path,
) -> None:
    first, _ = make_entries(tmp_path)
    sub = SubagentInfo("sub-1", "sub-1", "general", "仓库任务", time.monotonic() - 10.0)

    class _FakeChat:
        background_running_count = 2
        running_subagents = (sub,)
        waiting_for_subagents = True
        turn_running = False
        stopping = False
        streaming_thinking = False
        pending_steers = ()
        pending_queues = ()
        queue_paused = False
        last_outcome = ""
        model_wait = None
        pending_request = None
        awaiting_steered_reply = False
        goal_snapshot = None
        goal_running = False
        goal_active_elapsed = None
        goal_check_progress = None

    text, state = activity_status(_FakeChat(), 80, None)
    assert state == "status-busy"
    assert "waiting for 1 subagent" in text
    assert "⟳ 2 bg" in text
    assert "ctrl+c stop" in text
