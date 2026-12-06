"""Scripted model coverage of the in-process Subagent tool and delivery protocol."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from snow_agent.core import agent_loop
from snow_agent.core.agent_background import SubagentNotification, format_background_notification
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import (
    AgentSession,
    BackgroundNotificationDelivered,
    LoopLimits,
    ToolCallFinished,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry, thinking_choices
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

ENTRY = ModelEntry(
    "local/parent", "local", "openai", "https://example.invalid/v1", "parent", Path("key"),
    reasoning_options=({"type": "effort", "values": ["medium", "high"]},),
)


def call(call_id: str, task: str, *, role: str = "general", background: bool = False) -> ToolCall:
    return ToolCall(call_id, "Subagent", {"role": role, "task": task, "background": background})


def write_role(config: Path, name: str, **overrides: Any) -> Path:
    path = config / "subagent" / name / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({
        "description": "Custom role description",
        "model": "default",
        "thinking": "default",
        "tools": "*",
        "system_prompt": "CUSTOM SYSTEM INSTRUCTIONS",
        "tag": "amber",
        **overrides,
    }), encoding="utf-8")
    return path


def install_adapter(monkeypatch, script):
    class Adapter:
        def __init__(self, entry):
            self.entry = entry

        async def stream(self, history, schemas, key, *, thinking=None):
            response = await script(self.entry, tuple(history), schemas, key, thinking)
            if isinstance(response, str):
                yield TextDelta(response)
                parts = (TextPart(response),)
            else:
                calls = tuple(response)
                for tool_call in calls:
                    yield tool_call
                parts = tuple(
                    ToolCallPart(c.call_id, c.name, c.arguments, json.dumps(c.arguments))
                    for c in calls
                )
            yield AssistantDone(NeutralMessage("assistant", parts))
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", Adapter)


async def turn(session, task, *, notifications=()):
    return [
        event async for event in session.run_turn(
            task, "parent-secret", initial_notifications=notifications
        )
    ]


def results(history):
    return {
        part.call_id: json.loads(part.content)
        for message in history
        for part in message.parts
        if isinstance(part, ToolResultPart)
    }


def tool_events(events):
    return {event.call_id: event.result for event in events if isinstance(event, ToolCallFinished)}


def test_role_seeding_validation_and_refresh(tmp_path):
    config = tmp_path / "config"
    tools = AgentTools(tmp_path, config_dir=config)
    initial = tools.load_subagent_roles()
    assert set(initial.roles) == {"explore", "general"}
    assert initial.roles["explore"].tag == "blue"
    assert initial.roles["general"].tag == "green"
    original = initial.roles["general"].path.read_bytes()
    explore = write_role(config, "explore", tools=["Glob"])
    previous = explore.read_bytes()
    custom = write_role(config, "special")
    broken = write_role(config, "broken", tools=["Oops"])
    bad_yaml = write_role(config, "bad-yaml")
    bad_yaml.write_text("description: [")  # malformed YAML
    refreshed = tools.load_subagent_roles()
    assert set(refreshed.roles) == {"explore", "general", "special"}
    assert refreshed.get("special").tag == "amber"
    assert refreshed.get("special").path == custom
    assert refreshed.roles["explore"].tools == {"Glob"}
    assert explore.read_bytes() == previous
    assert refreshed.roles["general"].path.read_bytes() == original
    assert "Custom role description" in refreshed.schema()["description"]
    assert "special" not in initial.schema()["description"]
    for role, path in (("broken", broken), ("bad-yaml", bad_yaml)):
        with pytest.raises(SnowError, match=str(path)) as captured:
            refreshed.get(role)
        assert captured.value.code == "subagent_role_invalid"
    with pytest.raises(SnowError, match="missing") as captured:
        refreshed.get("missing")
    assert captured.value.code == "subagent_role_not_found"


def test_sync_subagents_use_isolated_history_and_enforce_role_tools(tmp_path, monkeypatch):
    async def script(entry, history, schemas, key, thinking):
        names = {schema["name"] for schema in schemas}
        if history[0].role == "system":
            assert len([m for m in history if m.role == "user"]) == 1
            task = next(m["content"] for m in history if m.role == "user")
            assert "ROOT PRIVATE" not in repr(history)
            assert f"{tmp_path}" in history[0]["content"]
            if task == "discover":
                assert history[0]["content"].startswith("Investigate the assigned question.")
                assert names == root_names - {"Edit", "Write"}
                if not results(history):
                    return [
                        ToolCall("bad-edit", "Edit", {"path": "test.txt"}),
                        ToolCall("bad-write", "Write", {"path": "test.txt", "content": "bad"}),
                    ]
                assert {r["error"]["code"] for r in results(history).values()} == {"unknown_tool"}
                return "child evidence"
            assert task == "implement"
            assert "child evidence" not in repr(history)
            assert names == root_names
            assert "Complete the assigned task" in history[0]["content"]
            return "implemented"

        root_names.update(names)
        schema = next(schema for schema in schemas if schema["name"] == "Subagent")
        assert "explore: Find code paths" in schema["description"]
        assert "general: Handle a self-contained task" in schema["description"]
        paired = results(history)
        if not paired:
            return [call("one", "discover", role="explore"), call("two", "implement")]
        assert paired["one"]["data"]["reply"] == "child evidence"
        assert paired["two"]["data"]["reply"] == "implemented"
        assert not {"bad-edit", "bad-write"} & paired.keys()
        assert [m.parts[0].call_id for m in history if m.role == "tool"] == ["one", "two"]
        return "parent conclusion"

    root_names = set()
    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    events = asyncio.run(turn(session, "ROOT PRIVATE"))
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "parent conclusion"
    assert tool_events(events)["one"]["data"]["status"] == "completed"
    assert tool_events(events)["one"]["data"]["role"] == "explore"
    paired = tool_events(events)
    assert paired["one"]["data"]["run_id"] != paired["two"]["data"]["run_id"]
    assert not (tmp_path / "test.txt").exists()


@pytest.mark.parametrize("parent_level", [None, "high"])
def test_model_thinking_credentials_and_preflight_errors(tmp_path, monkeypatch, parent_level):
    config = tmp_path / "config"
    config.mkdir()
    models = config / "models.yaml"
    models.write_text(yaml.safe_dump({
        "default_model": "local/other",
        "providers": [{
            "id": "local",
            "protocol": "openai",
            "base_url": "https://example.invalid/v1",
            "api_key": "explicit-model-key",
            "models": [
                {"id": "parent", "reasoning_options": list(ENTRY.reasoning_options)},
                {"id": "other", "reasoning_options": [{"type": "effort", "values": ["low"]}]},
            ],
        }],
    }))
    for name, kwargs in {
        "inherit": {},
        "new-thinking": {"thinking": "medium"},
        "new-model": {"model": "local/other"},
        "explicit": {"model": "local/other", "thinking": "low"},
        "missing-model": {"model": "local/absent"},
        "broken": {"tag": 6},
    }.items():
        write_role(config, name, **kwargs)
    requests = {}

    async def script(entry, history, schemas, key, thinking):
        if history[0].role == "system":
            assert history[0]["content"].startswith("CUSTOM SYSTEM INSTRUCTIONS")
            task = history[1]["content"]
            requests[task] = (entry.id, key, thinking.effort if thinking else None)
            return task
        if not results(history):
            return [
                call(role, role, role=role)
                for role in ("inherit", "new-thinking", "new-model", "explicit",
                             "missing-model", "broken", "missing")
            ]
        return "done"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=config, model_config_path=models)
    thinking = next((c for c in thinking_choices(ENTRY) if c.effort == parent_level), None)
    session = AgentSession(ENTRY, tools, thinking=thinking)
    paired = tool_events(asyncio.run(turn(session, "parent")))
    assert requests["inherit"] == ("local/parent", "parent-secret", parent_level)
    assert requests["new-thinking"] == ("local/parent", "parent-secret", "medium")
    assert requests["explicit"] == ("local/other", "explicit-model-key", "low")
    if parent_level:
        assert "new-model" not in requests
        assert paired["new-model"]["error"]["code"] == "subagent_thinking_unsupported"
        assert "Supported levels: low" in paired["new-model"]["error"]["message"]
    else:
        assert requests["new-model"] == ("local/other", "explicit-model-key", None)
    assert paired["missing-model"]["error"]["code"] == "model_not_found"
    assert paired["broken"]["error"]["code"] == "subagent_role_invalid"
    assert paired["missing"]["error"]["code"] == "subagent_role_not_found"


@pytest.mark.parametrize("rollback", ["failed", "cancelled"])
def test_background_boundary_and_rollback_redelivery(tmp_path, monkeypatch, rollback):
    async def run():
        allow_child = asyncio.Event()
        failed = False
        parent_injected = []

        async def script(entry, history, schemas, key, thinking):
            nonlocal failed
            if history[0].role == "system":
                await allow_child.wait()
                return "private outcome"

            latest = history[-1]
            if latest["content"] == "first turn" and not results(history):
                return [call("spawn", "isolated task", background=True)]
            if latest.role == "tool":
                assert results(history)["spawn"]["data"]["status"] == "started"
                assert session.has_running_subagents
                allow_child.set()
                assert await session.background.wait_for_change(timeout=2)
                return "intermediate reply"
            if latest["content"].startswith("[Background Subagent Completed:"):
                parent_injected.append(latest["content"])
                if not failed:
                    failed = True
                    assert [m.role for m in history] == [
                        "user", "assistant", "tool", "assistant", "user",
                    ]
                    if rollback == "failed":
                        raise SnowError("fixture_failure", "simulated parent failure")
                    session.cancel()
                return "committed reply"
            assert latest["content"] in ("resume", "one more turn")
            return "boundary"

        install_adapter(monkeypatch, script)
        tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
        session = AgentSession(ENTRY, tools)
        events = await turn(session, "first turn")
        initial = tool_events(events)["spawn"]["data"]
        delivered = next(e for e in events if isinstance(e, BackgroundNotificationDelivered))
        notification = delivered.notifications[0]
        assert isinstance(notification, SubagentNotification)
        assert notification.run_id == initial["run_id"]
        assert notification.result["data"]["reply"] == "private outcome"
        assert isinstance(events[-1], TurnFailed if rollback == "failed" else TurnCancelled)
        assert events[-1].rolled_back_notifications == (notification,)
        assert not session.conversation_history
        assert session.background.pending_deliveries() == (notification,)
        events = await turn(session, "resume")
        assert events[-1].reply == "committed reply"
        assert not session.background.has_pending_deliveries
        await turn(session, "one more turn")
        assert parent_injected == [format_background_notification(notification)] * 2
        assert sum(
            "[Background Subagent Completed:" in message["content"]
            for message in session.conversation_history
            if message.role == "user"
        ) == 1

    asyncio.run(run())


def test_depth_limit_and_nested_background_results_are_private(tmp_path, monkeypatch):
    async def script(entry, history, schemas, key, thinking):
        if history[0].role != "system":
            if not results(history):
                return [call("depth-1", "start grandchild")]
            assert results(history)["depth-1"]["data"]["reply"] == "child integrated grandchild"
            assert "grandchild evidence" not in repr(history)
            return "done"
        task = history[1]["content"]
        if task == "start grandchild":
            if not results(history):
                return [call("depth-2", "probe limit", background=True)]
            if history[-1].role == "user":
                assert "grandchild evidence" in history[-1]["content"]
                return "child integrated grandchild"
            return "child waiting"
        assert task == "probe limit"
        limit = results(history).get("depth-3")
        if not limit:
            return [call("depth-3", "must never start")]
        assert limit["error"]["code"] == "subagent_depth_limit"
        return "grandchild evidence"

    install_adapter(monkeypatch, script)
    session = AgentSession(ENTRY, AgentTools(tmp_path, config_dir=tmp_path / "config"))
    assert asyncio.run(turn(session, "root"))[-1].reply == "done"
    assert not session.has_running_subagents


def test_tree_capacity_and_slot_reuse_with_running_descendants(tmp_path, monkeypatch):
    async def run():
        release = asyncio.Event()
        grandchild_started = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            paired = results(history)
            if history[0].role == "system":
                task = history[1]["content"]
                if task == "intermediate child":
                    if not paired:
                        return [call("nested", "grandchild")]
                    return "intermediate finished"
                if task == "grandchild":
                    grandchild_started.set()
                if task != "after release":
                    await release.wait()
                return "child complete"
            if not paired:
                return [call("child", "intermediate child", background=True)]
            if "overflow" not in paired:
                await grandchild_started.wait()
                return [
                    call("leaf1", "first leaf", background=True),
                    call("leaf2", "second leaf", background=True),
                    call("overflow", "must never start"),
                ]
            if paired["overflow"]["error"]["code"] != "subagent_concurrency_limit":
                pytest.fail("the subtree failed to enforce its shared capacity")
            if "retry" not in paired:
                release.set()
                while session.has_running_subagents:
                    await asyncio.sleep(0)
                return [call("retry", "after release")]
            assert paired["retry"]["data"]["reply"] == "child complete"
            return "done"

        install_adapter(monkeypatch, script)
        session = AgentSession(ENTRY, AgentTools(tmp_path, config_dir=tmp_path / "config"))
        events = await asyncio.wait_for(turn(session, "root"), 4)
        assert events[-1].reply == "done"
        assert tool_events(events)["overflow"]["error"]["code"] == "subagent_concurrency_limit"
        assert not session.background.has_running

    asyncio.run(run())


def test_background_failure_and_bounded_reply_keep_their_run_ids(tmp_path, monkeypatch):
    async def run():
        release = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                task = history[1]["content"]
                if task == "huge reply":
                    return "汉" * 1000
                await release.wait()
                raise SnowError("fixture_error", "child error")
            if not results(history):
                return [call("large", "huge reply"), call("failure", "fail", background=True)]
            return "done"

        install_adapter(monkeypatch, script)
        session = AgentSession(
            ENTRY,
            AgentTools(tmp_path, config_dir=tmp_path / "config"),
            limits=LoopLimits(max_tool_result_bytes=300),
        )
        paired = tool_events(await turn(session, "root"))
        large = paired["large"]
        assert large["truncated"]
        assert large["data"]["reply"]
        assert large["data"]["status"] == "completed"
        assert len(json.dumps(large).encode()) <= 300
        release.set()
        assert await session.background.wait_for_change(timeout=2)
        notification = session.background.pop_next_delivery()
        assert notification.run_id == paired["failure"]["data"]["run_id"]
        assert notification.status == "failed"
        assert notification.result["error"] == {"code": "fixture_error", "message": "child error"}
        continuation = format_background_notification(notification)
        await turn(session, continuation, notifications=(notification,))
        assert not session.background.has_pending_deliveries

    asyncio.run(run())


def test_cancel_cascades_while_idle_and_close_discards_old_results(tmp_path, monkeypatch):
    async def run():
        leaf_started = asyncio.Event()
        leaf_closed = asyncio.Event()
        parent_started = asyncio.Event()
        parent_closed = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                if history[1]["content"] == "branch":
                    return [call("leaf", "leaf waiting")]
                leaf_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    leaf_closed.set()
            if history[-1]["content"] == "launch":
                return [call("branch", "branch", background=True)]
            if history[-1]["content"] == "hold parent turn":
                parent_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    parent_closed.set()
            return "root done"

        install_adapter(monkeypatch, script)
        tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
        old = AgentSession(ENTRY, tools)
        for discard in (False, True):
            leaf_started.clear()
            leaf_closed.clear()
            events = await turn(old, "launch")
            spawned = tool_events(events)["branch"]["data"]["run_id"]
            await asyncio.wait_for(leaf_started.wait(), 2)
            if discard:
                await old.close_subagents()
                assert not old.background.has_pending_deliveries
                newer = AgentSession(ENTRY, tools)
                assert (await turn(newer, "new chat"))[-1].reply == "root done"
                assert "[Background Subagent" not in repr(newer.history)
            else:
                parent = asyncio.create_task(turn(old, "hold parent turn"))
                await asyncio.wait_for(parent_started.wait(), 2)
                old.cancel()
                stopped = await asyncio.wait_for(parent, 2)
                assert isinstance(stopped[-1], TurnCancelled)
                assert parent_closed.is_set()
                assert await old.background.wait_for_change(timeout=2)
                notification = old.background.pop_next_delivery()
                assert notification.run_id == spawned
                assert notification.status == "cancelled"
                await turn(
                    old, format_background_notification(notification),
                    notifications=(notification,),
                )
            assert leaf_closed.is_set()
            assert not old.has_running_subagents

    asyncio.run(run())


def test_child_keeps_its_selected_model_and_thinking_after_parent_switch(tmp_path, monkeypatch):
    async def run():
        child_started = asyncio.Event()
        release_child = asyncio.Event()
        original = thinking_choices(ENTRY)[-1]
        requests = []

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                requests.append((entry.id, thinking))
                if not results(history):
                    child_started.set()
                    await release_child.wait()
                    return [ToolCall("lookup", "Glob", {"pattern": "*.md"})]
                return "child finished"
            if not results(history):
                return [call("child", "using launch model", background=True)]
            return "parent done"

        install_adapter(monkeypatch, script)
        session = AgentSession(
            ENTRY, AgentTools(tmp_path, config_dir=tmp_path / "config"), thinking=original
        )
        assert (await turn(session, "root"))[-1].reply == "parent done"
        await asyncio.wait_for(child_started.wait(), 2)
        switched = ModelEntry(
            "local/switched", "local", "openai", ENTRY.base_url, "switched", Path("key")
        )
        session.switch_model(switched)
        release_child.set()
        assert await session.background.wait_for_change(timeout=2)
        notification = session.background.pop_next_delivery()
        assert notification.result["data"]["reply"] == "child finished"
        assert requests == [(ENTRY.id, original)] * 2

    asyncio.run(run())
