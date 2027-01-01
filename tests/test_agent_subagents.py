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
from snow_agent.core.agent_skills import SkillExclusion, project_skills_dir, global_skills_dir
from snow_agent.core.agent_subagents import MAX_SUBAGENT_DEPTH, SubagentTree
from snow_agent.core.agent_tool_results import serialized_bytes
from snow_agent.core.agent_tools import FileChange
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
        def __init__(self, entry, session_id=None):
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
    assert set(initial.roles) == {"browser", "explore", "general"}
    assert initial.roles["explore"].tag == "blue"
    assert initial.roles["explore"].tools == {
        "Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash",
    }
    assert initial.roles["general"].tag == "green"
    assert initial.roles["general"].tools == {
        "Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash", "Write", "Edit",
    }
    original = initial.roles["general"].path.read_bytes()
    explore = write_role(config, "explore", tools=["Glob", "Write", "Edit", "Subagent"])
    previous = explore.read_bytes()
    custom = write_role(config, "special")
    legacy = write_role(
        config, "legacy", tools=["Read", "Subagent", "Skill", "SkillCreate", "Snow"]
    )
    broken = write_role(config, "broken", tools=["Oops"])
    bad_yaml = write_role(config, "bad-yaml")
    bad_yaml.write_text("description: [")  # malformed YAML
    refreshed = tools.load_subagent_roles()
    assert set(refreshed.roles) == {"browser", "explore", "general", "legacy", "special"}
    assert refreshed.get("special").tag == "amber"
    assert refreshed.get("special").path == custom
    assert refreshed.get("special").tools == initial.roles["general"].tools
    assert refreshed.roles["explore"].tools == {"Glob"}
    assert refreshed.get("legacy").tools == {"Read"}
    assert legacy.exists()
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


def raw_role(config: Path, name: str, **fields: Any) -> Path:
    path = config / "subagent" / name / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(fields), encoding="utf-8")
    return path


def test_role_without_tag_loads_and_still_validates_other_fields(tmp_path, monkeypatch):
    config = tmp_path / "config"
    path = raw_role(
        config,
        "auditor",
        description="Verify receipts against a manifest.",
        model="default",
        thinking="default",
        tools=["Read", "Glob", "Grep"],
        system_prompt="Cite the two filenames. Never write files.",
    )
    tools = AgentTools(tmp_path, config_dir=config)
    audited = tools.load_subagent_roles().get("auditor")
    assert audited.tag == ""
    assert audited.tools == {"Read", "Glob", "Grep"}

    async def script(entry, history, schemas, key, thinking):
        if history[0].role == "system":
            assert history[0]["content"].startswith("Cite the two filenames.")
            return "auditor result"
        if not results(history):
            return [call("audit", "verify receipts", role="auditor")]
        assert results(history)["audit"]["data"]["reply"] == "auditor result"
        return "parent done"

    install_adapter(monkeypatch, script)
    session = AgentSession(ENTRY, tools)
    events = asyncio.run(turn(session, "parent"))
    paired = tool_events(events)
    assert paired["audit"]["ok"] is True
    assert paired["audit"]["data"]["status"] == "completed"
    assert paired["audit"]["data"]["role"] == "auditor"

    for bad_tag in ("", "   ", 6, None):
        raw_role(
            config,
            "auditor",
            description="Verify receipts against a manifest.",
            model="default",
            thinking="default",
            tools=["Read"],
            system_prompt="Cite the two filenames. Never write files.",
            tag=bad_tag,
        )
        with pytest.raises(SnowError, match=str(path)) as captured:
            tools.load_subagent_roles().get("auditor")
        assert captured.value.code == "subagent_role_invalid"
        assert "'tag'" in str(captured.value)

    raw_role(
        config,
        "auditor",
        description="Verify receipts against a manifest.",
        model="default",
        thinking="default",
        tools=["Read", "UnknownProbe"],
        system_prompt="Cite the two filenames. Never write files.",
    )
    with pytest.raises(SnowError, match=str(path)) as captured:
        tools.load_subagent_roles().get("auditor")
    assert captured.value.code == "subagent_role_invalid"
    assert "UnknownProbe" in str(captured.value)


def test_sync_subagents_use_isolated_history_and_enforce_role_tools(tmp_path, monkeypatch):
    config = tmp_path / "config"
    write_role(config, "custom-star", tools="*")
    write_role(config, "custom-subset", tools=["Read", "Subagent"])
    (tmp_path / "note.txt").write_text("before\n", encoding="utf-8")

    async def script(entry, history, schemas, key, thinking):
        names = {schema["name"] for schema in schemas}
        if history[0].role == "system":
            users = [m["content"] for m in history if m.role == "user"]
            task = users[-1]
            assert "ROOT PRIVATE" not in repr(history)
            assert f"{tmp_path}" not in history[0]["content"]
            assert any(f"{tmp_path}" in text for text in users)
            assert "Subagent" not in names
            if task == "discover":
                assert history[0]["content"].startswith("Investigate the assigned question.")
                assert names == {"Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash"}
                if not results(history):
                    return [
                        ToolCall("bad-edit", "Edit", {"file_path": "note.txt"}),
                        ToolCall("bad-write", "Write", {"file_path": "test.txt", "content": "bad"}),
                        call("bad-sub", "nested"),
                        ToolCall("run-bash", "Bash", {"command": "echo explore-bash"}),
                    ]
                paired = results(history)
                assert paired["bad-edit"]["error"]["code"] == "unknown_tool"
                assert paired["bad-write"]["error"]["code"] == "unknown_tool"
                assert paired["bad-sub"]["error"]["code"] == "unknown_tool"
                assert paired["run-bash"]["ok"] is True
                assert "explore-bash" in paired["run-bash"]["data"]["stdout"]
                return "child evidence"
            if task == "implement":
                assert "child evidence" not in repr(history)
                assert names == root_names - {"Subagent", "HistorySearch", "HistoryRead"}
                assert "Complete the assigned task" in history[0]["content"]
                if not results(history):
                    return [
                        ToolCall("ok-write", "Write", {"file_path": "created.txt", "content": "hi\n"}),
                        ToolCall(
                            "ok-edit",
                            "Edit",
                            {
                                "file_path": "note.txt",
                                "old_string": "before",
                                "new_string": "after",
                            },
                        ),
                        call("bad-sub", "nested"),
                    ]
                paired = results(history)
                assert paired["ok-write"]["ok"] is True
                assert paired["ok-edit"]["ok"] is True
                assert paired["bad-sub"]["error"]["code"] == "unknown_tool"
                return "implemented"
            if task == "custom-star":
                assert names == root_names - {"Subagent", "HistorySearch", "HistoryRead"}
                if not results(history):
                    return [call("bad-sub", "nested")]
                assert results(history)["bad-sub"]["error"]["code"] == "unknown_tool"
                return "custom-star-ok"
            assert task == "custom-subset"
            assert names == {"Read"}
            if not results(history):
                return [call("bad-sub", "nested")]
            assert results(history)["bad-sub"]["error"]["code"] == "unknown_tool"
            return "custom-subset-ok"

        root_names.update(names)
        assert {"Subagent", "HistorySearch", "HistoryRead"} <= names
        schema = next(schema for schema in schemas if schema["name"] == "Subagent")
        assert "explore: Find code paths" in schema["description"]
        assert "general: Handle a self-contained task" in schema["description"]
        paired = results(history)
        if not paired:
            return [
                call("one", "discover", role="explore"),
                call("two", "implement"),
                call("three", "custom-star", role="custom-star"),
                call("four", "custom-subset", role="custom-subset"),
            ]
        assert paired["one"]["data"]["reply"] == "child evidence"
        assert paired["two"]["data"]["reply"] == "implemented"
        assert paired["three"]["data"]["reply"] == "custom-star-ok"
        assert paired["four"]["data"]["reply"] == "custom-subset-ok"
        assert not {"bad-edit", "bad-write", "bad-sub"} & paired.keys()
        assert [m.parts[0].call_id for m in history if m.role == "tool"] == [
            "one", "two", "three", "four",
        ]
        return "parent conclusion"

    root_names = set()
    install_adapter(monkeypatch, script)
    # Remove the pre-written explore override after checking legacy explore loading above?
    # Keep it here to also verify legacy explore config listing Write & Subagent drops both.
    tools = AgentTools(tmp_path, config_dir=config)
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    events = asyncio.run(turn(session, "ROOT PRIVATE"))
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "parent conclusion"
    assert {f.path: f.change for f in events[-1].files} == {
        "created.txt": "created", "note.txt": "modified",
    }
    assert tool_events(events)["one"]["data"]["status"] == "completed"
    assert tool_events(events)["one"]["data"]["role"] == "explore"
    paired = tool_events(events)
    assert paired["one"]["data"]["run_id"] != paired["two"]["data"]["run_id"]
    assert not (tmp_path / "test.txt").exists()
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "hi\n"
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "after\n"

    # Legacy explore config listing Write / Edit / Subagent still loads and drops them.
    write_role(
        config,
        "explore",
        tools=["Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash", "Write", "Edit", "Subagent"],
    )
    legacy_tools = AgentTools(tmp_path, config_dir=config)
    legacy_explore = legacy_tools.load_subagent_roles().get("explore")
    assert legacy_explore.tools == {"Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash"}
    legacy_child = legacy_tools.for_subagent(legacy_explore.tools)
    assert legacy_child.execute("Write", {"file_path": "x.txt", "content": "no"})["error"]["code"] == "unknown_tool"
    assert legacy_child.execute("Subagent", {"role": "general", "task": "no"})["error"]["code"] == "unknown_tool"


def test_parent_reports_only_subagent_tool_windows(tmp_path, monkeypatch):
    """A subagent hands its parent what its own tools wrote, in call order: the
    window of its Bash call and the path of its Write. A file another process
    writes between a child's tool call and its final answer is nobody's."""
    ws = tmp_path / "ws"
    ws.mkdir()  # the config dir stays outside the observed workspace

    async def script(entry, history, schemas, key, thinking):
        if history[0].role == "system":
            task = next(m["content"] for m in reversed(history) if m.role == "user")
            paired = results(history)
            if task == "run a command":
                if not paired:
                    return [ToolCall("inside", "Bash", {"command": "echo in > inside.txt"})]
                assert paired["inside"]["ok"] is True
                # Another process writes while the child is answering.
                (ws / "outside.txt").write_text("other process", encoding="utf-8")
                return "ran the command"
            assert task == "write a file"
            if not paired:
                return [
                    ToolCall("direct", "Write", {"file_path": "written.txt", "content": "hi\n"})
                ]
            assert paired["direct"]["ok"] is True
            return "wrote the file"
        if not results(history):
            return [call("one", "run a command"), call("two", "write a file")]
        return "parent done"

    install_adapter(monkeypatch, script)
    session = AgentSession(ENTRY, AgentTools(ws, config_dir=tmp_path / "config"))
    events = asyncio.run(turn(session, "parent"))
    assert isinstance(events[-1], TurnFinished)
    assert set(events[-1].files) == {
        FileChange("inside.txt", "created"), FileChange("written.txt", "created"),
    }
    assert sorted(path.name for path in ws.iterdir()) == [
        "inside.txt", "outside.txt", "written.txt",
    ]
    assert (ws / "outside.txt").read_text(encoding="utf-8") == "other process"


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
            task = next(m["content"] for m in reversed(history) if m.role == "user")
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


def test_subagents_cannot_spawn_children_and_depth_limit_is_one(tmp_path, monkeypatch):
    child_sessions = 0
    tree = SubagentTree()
    assert MAX_SUBAGENT_DEPTH == 1
    tree.check_capacity(0)
    with pytest.raises(SnowError) as captured:
        tree.check_capacity(1)
    assert captured.value.code == "subagent_depth_limit"

    async def script(entry, history, schemas, key, thinking):
        nonlocal child_sessions
        names = {schema["name"] for schema in schemas}
        if history[0].role == "system":
            assert "Subagent" not in names
            limit = results(history).get("nested")
            if not limit:
                child_sessions += 1
                return [call("nested", "must never start")]
            assert limit["error"]["code"] == "unknown_tool"
            return "child resisted nesting"
        if not results(history):
            return [call("c1", "try nest", role="general"), call("c2", "try nest", role="explore")]
        assert results(history)["c1"]["data"]["reply"] == "child resisted nesting"
        assert results(history)["c2"]["data"]["reply"] == "child resisted nesting"
        return "done"

    install_adapter(monkeypatch, script)
    session = AgentSession(ENTRY, AgentTools(tmp_path, config_dir=tmp_path / "config"))
    assert asyncio.run(turn(session, "root"))[-1].reply == "done"
    assert child_sessions == 2
    assert not session.has_running_subagents


def test_parallel_sync_and_background_subagents_have_no_concurrency_cap(tmp_path, monkeypatch):
    """Sync and background subagents run concurrently with no cap and pair in call order."""
    async def run():
        sync_count = 5
        bg_count = 5
        sync_started = 0
        bg_started = 0
        all_sync_started = asyncio.Event()
        all_bg_started = asyncio.Event()
        release_sync = asyncio.Event()
        release_bg = asyncio.Event()
        finished_order: list[str] = []

        async def script(entry, history, schemas, key, thinking):
            nonlocal sync_started, bg_started
            paired = results(history)
            if history[0].role == "system":
                task = next(m["content"] for m in reversed(history) if m.role == "user")
                if task.startswith("sync-"):
                    sync_started += 1
                    if sync_started == sync_count:
                        all_sync_started.set()
                    await release_sync.wait()
                    # Stagger finishes in reverse order to verify in-order pairing.
                    idx = int(task.split("-")[1])
                    await asyncio.sleep((sync_count - idx) * 0.01)
                    finished_order.append(task)
                    return f"done-{task}"
                bg_started += 1
                if bg_started == bg_count:
                    all_bg_started.set()
                await release_bg.wait()
                return f"done-{task}"

            if not paired:
                return [call(f"s{i}", f"sync-{i}") for i in range(sync_count)]
            if "b0" not in paired:
                assert [paired[f"s{i}"]["data"]["reply"] for i in range(sync_count)] == [
                    f"done-sync-{i}" for i in range(sync_count)
                ]
                return [call(f"b{i}", f"bg-{i}", background=True) for i in range(bg_count)]
            await asyncio.wait_for(all_bg_started.wait(), 3)
            assert all(paired[f"b{i}"]["data"]["status"] == "started" for i in range(bg_count))
            release_bg.set()
            while session.has_running_subagents:
                await asyncio.sleep(0.01)
            return "all-done"

        install_adapter(monkeypatch, script)
        session = AgentSession(ENTRY, AgentTools(tmp_path, config_dir=tmp_path / "config"))

        async def release_when_sync_ready():
            await asyncio.wait_for(all_sync_started.wait(), 3)
            release_sync.set()

        releaser = asyncio.create_task(release_when_sync_ready())
        events = await asyncio.wait_for(turn(session, "root"), 5)
        await releaser
        assert events[-1].reply == "all-done"
        assert sync_started == sync_count
        assert bg_started == bg_count
        assert len(finished_order) == sync_count
        assert not session.has_running_subagents
        assert not session.background.has_running
        # Verify parent history preserved exact original call order for sync subagents.
        tool_msgs = [
            m.parts[0].call_id
            for m in session.conversation_history
            if m.role == "tool"
        ]
        assert tool_msgs[:sync_count] == [f"s{i}" for i in range(sync_count)]

    asyncio.run(run())


def test_background_failure_and_bounded_reply_keep_their_run_ids(tmp_path, monkeypatch):
    async def run():
        release = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                task = next(m["content"] for m in reversed(history) if m.role == "user")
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
        assert serialized_bytes(large) <= 300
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
        child_started = asyncio.Event()
        child_closed = asyncio.Event()
        parent_started = asyncio.Event()
        parent_closed = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                child_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    child_closed.set()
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
            child_started.clear()
            child_closed.clear()
            events = await turn(old, "launch")
            spawned = tool_events(events)["branch"]["data"]["run_id"]
            await asyncio.wait_for(child_started.wait(), 2)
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
            assert child_closed.is_set()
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


def _write_skill(root: Path, name: str, description: str, body: str | None = None) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    default_body = f"# {name}\\n\\nBody of {name}."
    text = f"---\nname: {name}\ndescription: {description}\n---\n\n{body or default_body}\n"
    skill_md = directory / "SKILL.md"
    skill_md.write_text(text, encoding="utf-8")
    return skill_md


def test_subagent_skill_scope_excludes_builtin_snow_and_supports_custom_exclusions(
    tmp_path, monkeypatch
):
    config = tmp_path / "config"
    config.mkdir()
    _write_skill(project_skills_dir(tmp_path), "proj-skill", "Project skill.")
    _write_skill(global_skills_dir(config), "glob-skill", "Global skill.")
    _write_skill(project_skills_dir(tmp_path), "layered", "Project layered.")
    _write_skill(global_skills_dir(config), "layered", "Global layered.")
    write_role(config, "custom")

    root_tools = AgentTools(tmp_path, config_dir=config)
    builtin_snow = root_tools.list_skills().find("snow")
    assert builtin_snow is not None and builtin_snow.source == "builtin"
    symlink_to_snow = tmp_path / "snow-alias.md"
    symlink_to_snow.symlink_to(builtin_snow.path)

    # Root can discover, resolve and Read builtin snow as well as other skills.
    assert "- snow [builtin] " in root_tools.primer()
    assert root_tools.resolve_skill("/snow") is not None
    assert root_tools.execute("Read", {"file_path": str(builtin_snow.path)})["ok"] is True
    assert root_tools.execute("Read", {"file_path": "snow-alias.md"})["ok"] is True

    # Verify child toolset directly for discovery, resolution and Read blocking.
    child_tools = root_tools.for_subagent(frozenset({"Read", "Bash"}))
    assert child_tools.list_skills().find("snow") is None
    assert child_tools.resolve_skill("/snow") is None
    assert "- snow [builtin] " not in child_tools.primer()
    for kept in ("proj-skill", "glob-skill", "skill-creator", "plan-drafting"):
        entry = child_tools.list_skills().find(kept)
        assert entry is not None
        assert f"- {kept} [{entry.source}] " in child_tools.primer()
        assert child_tools.resolve_skill(f"/{kept}") is not None
        assert child_tools.execute("Read", {"file_path": str(entry.path)})["ok"] is True
    for blocked_path in (str(builtin_snow.path), "snow-alias.md"):
        res = child_tools.execute("Read", {"file_path": blocked_path})
        assert res["ok"] is False and res["error"]["code"] == "skill_not_allowed"

    # Independent project or global snow override stays available to children,
    # while builtin snow's path/symlink stays blocked.
    proj_snow = _write_skill(project_skills_dir(tmp_path), "snow", "Project snow.")
    assert child_tools.list_skills().find("snow").source == "project"
    assert child_tools.resolve_skill("/snow").source == "project"
    assert "- snow [project] " in child_tools.primer()
    assert child_tools.execute("Read", {"file_path": str(proj_snow)})["ok"] is True
    assert child_tools.execute("Read", {"file_path": str(builtin_snow.path)})["error"]["code"] == "skill_not_allowed"
    assert child_tools.execute("Read", {"file_path": "snow-alias.md"})["error"]["code"] == "skill_not_allowed"
    proj_snow.unlink()
    proj_snow.parent.rmdir()

    glob_snow = _write_skill(global_skills_dir(config), "snow", "Global snow.")
    assert child_tools.list_skills().find("snow").source == "global"
    assert child_tools.resolve_skill("/snow").source == "global"
    assert child_tools.execute("Read", {"file_path": str(glob_snow)})["ok"] is True
    assert child_tools.execute("Read", {"file_path": str(builtin_snow.path)})["error"]["code"] == "skill_not_allowed"
    glob_snow.unlink()
    glob_snow.parent.rmdir()

    # Reusable exclusion rule on root is inherited by subagent and keeps layer masking:
    # excluding ("project", "layered") hides layered completely rather than exposing global.
    layered_proj = project_skills_dir(tmp_path) / "layered" / "SKILL.md"
    layered_link = tmp_path / "layered-link.md"
    layered_link.symlink_to(layered_proj)
    filtered_root = AgentTools(
        tmp_path,
        config_dir=config,
        excluded_skills=(SkillExclusion(name="layered", source="project"),),
    )
    assert filtered_root.list_skills().find("layered") is None
    assert filtered_root.resolve_skill("/layered") is None
    assert filtered_root.list_skills().find("snow").source == "builtin"
    assert filtered_root.execute("Read", {"file_path": str(layered_proj)})["error"]["code"] == "skill_not_allowed"
    assert filtered_root.execute("Read", {"file_path": "layered-link.md"})["error"]["code"] == "skill_not_allowed"

    # End-to-end scripted turn across explore, general, and custom subagents.
    async def script(entry, history, schemas, key, thinking):
        if history[0].role == "system":
            system = history[0]["content"]
            primer = next(
                m["content"] for m in history
                if m.role == "user" and "Skills available" in m["content"]
            )
            assert "- snow [builtin] " not in primer
            assert "- layered " not in primer
            assert "- proj-skill [project] " in primer
            assert "- glob-skill [global] " in primer
            assert "- skill-creator [builtin] " in primer
            assert "parent session" in system
            if not results(history):
                return [
                    ToolCall("read-snow", "Read", {"file_path": str(builtin_snow.path)}),
                    ToolCall("read-alias", "Read", {"file_path": "snow-alias.md"}),
                    ToolCall("read-layered", "Read", {"file_path": str(layered_proj)}),
                    ToolCall("read-proj", "Read", {"file_path": str(project_skills_dir(tmp_path) / "proj-skill" / "SKILL.md")}),
                ]
            paired = results(history)
            assert paired["read-snow"]["error"]["code"] == "skill_not_allowed"
            assert paired["read-alias"]["error"]["code"] == "skill_not_allowed"
            assert paired["read-layered"]["error"]["code"] == "skill_not_allowed"
            assert paired["read-proj"]["ok"] is True
            return "verified"
        if not results(history):
            return [
                call("e", "check", role="explore"),
                call("g", "check", role="general"),
                call("c", "check", role="custom"),
            ]
        return "all checked"

    install_adapter(monkeypatch, script)
    session = AgentSession(ENTRY, filtered_root, primer=filtered_root.primer())
    events = asyncio.run(turn(session, "verify skills"))
    assert events[-1].reply == "all checked"


def test_subagent_title_display_id_and_duration_metadata(tmp_path, monkeypatch):
    async def run():
        release = asyncio.Event()
        child_started = asyncio.Event()

        async def script(entry, history, schemas, key, thinking):
            if history[0].role == "system":
                task = next(m["content"] for m in reversed(history) if m.role == "user")
                if "bg task" in task:
                    child_started.set()
                    await release.wait()
                    return "bg done"
                return "sync done"
            if not results(history):
                schema = next(s for s in schemas if s["name"] == "Subagent")
                assert "title" in schema["parameters"]["properties"]
                return [
                    ToolCall(
                        "sync-1",
                        "Subagent",
                        {"role": "general", "task": "first line summary\nsecond line detail"},
                    ),
                    ToolCall(
                        "bg-1",
                        "Subagent",
                        {
                            "role": "general",
                            "title": "主仓库 bug 验证",
                            "task": "bg task body",
                            "background": True,
                        },
                    ),
                    ToolCall(
                        "bad-title",
                        "Subagent",
                        {"role": "general", "title": "   ", "task": "ignored"},
                    ),
                ]
            return "dispatched"

        install_adapter(monkeypatch, script)
        tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
        session = AgentSession(ENTRY, tools)
        events = await turn(session, "parent")
        paired = tool_events(events)

        assert paired["bad-title"]["ok"] is False
        assert paired["bad-title"]["error"]["code"] == "invalid_params"

        sync_data = paired["sync-1"]["data"]
        assert sync_data["display_id"] == "sub-1"
        assert sync_data["title"] == "first line summary"
        assert isinstance(sync_data["duration_ms"], int) and sync_data["duration_ms"] >= 0

        bg_data = paired["bg-1"]["data"]
        assert bg_data["status"] == "started"
        assert bg_data["display_id"] == "sub-2"
        assert bg_data["title"] == "主仓库 bug 验证"

        await asyncio.wait_for(child_started.wait(), 2)
        running = tools.background.running_subagents()
        assert len(running) == 1
        assert running[0].run_id == bg_data["run_id"]
        assert running[0].display_id == "sub-2"
        assert running[0].title == "主仓库 bug 验证"
        assert running[0].elapsed_ms() >= 0

        release.set()
        assert await tools.background.wait_for_change(timeout=2)
        assert tools.background.running_subagents() == ()
        assert tools.background.has_pending_subagent_deliveries
        notif = tools.background.pop_next_delivery()
        assert isinstance(notif, SubagentNotification)
        assert notif.display_id == "sub-2"
        assert notif.title == "主仓库 bug 验证"
        assert isinstance(notif.duration_ms, int) and notif.duration_ms >= 0
        assert notif.result["data"]["display_id"] == "sub-2"
        assert notif.result["data"]["title"] == "主仓库 bug 验证"
        assert notif.result["data"]["duration_ms"] == notif.duration_ms

    asyncio.run(run())
