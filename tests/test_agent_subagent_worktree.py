"""Stage 4 tests for subagent role-level git worktree isolation."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from snow_agent.core import agent_loop
from snow_agent.core.agent_background import SubagentNotification, format_background_notification
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_events import TurnCancelled, TurnFinished
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import PLAN
from snow_agent.core.agent_prompt import DEFAULT_SYSTEM_PROMPT
from snow_agent.core.agent_subagent_roles import load_subagent_roles, plan_roles
from snow_agent.core.agent_tool_results import bounded_subagent_result
from snow_agent.core.agent_worktree import (
    ENTER_WORKTREE_TOOL,
    ensure_worktree,
    list_worktrees,
    remove_worktree,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path.resolve()


def _entry(tmp_path: Path) -> ModelEntry:
    key = tmp_path / "k.env"
    if not key.exists():
        key.write_text("fake-key\n", encoding="utf-8")
    return ModelEntry(
        id="local/test",
        provider="local",
        protocol="openai",
        base_url="https://example.invalid/v1",
        model="test",
        api_key_path=key,
    )


def _write_role(
    cfg_dir: Path,
    role_id: str,
    *,
    tools: Any = "*",
    isolation: Any = None,
    description: str = "Custom role",
) -> Path:
    role_dir = cfg_dir / "subagent" / role_id
    role_dir.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "description": description,
        "model": "default",
        "thinking": "default",
        "tools": tools,
        "system_prompt": f"You are {role_id}.",
    }
    if isolation is not None:
        doc["isolation"] = isolation
    path = role_dir / "config.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _reply(text: str) -> list[Any]:
    return [
        AdapterTextDelta(text),
        AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
        StreamDone(),
    ]


def _calls(items: list[tuple[str, str, dict[str, Any]]]) -> list[Any]:
    events: list[Any] = []
    parts: list[ToolCallPart] = []
    for call_id, name, args in items:
        events.append(AdapterToolCall(call_id=call_id, name=name, arguments=args))
        parts.append(ToolCallPart(call_id, name, args, json.dumps(args)))
    events.append(AssistantDone(NeutralMessage("assistant", tuple(parts))))
    events.append(StreamDone())
    return events


def _results(messages: list[NeutralMessage]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for msg in messages:
        for part in msg.parts:
            if isinstance(part, ToolResultPart):
                out[part.call_id] = json.loads(part.content)
    return out


class _RouterAdapter:
    """Adapter routing calls to a user-provided async or sync handler."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    async def stream(
        self, messages: list[NeutralMessage], tools: list[dict[str, Any]], api_key: str, **_kw: Any
    ) -> AsyncIterator[Any]:
        del api_key
        out = self._handler(messages, tools)
        if asyncio.iscoroutine(out):
            out = await out
        for evt in out:
            yield evt


def _is_parent(messages: list[NeutralMessage]) -> bool:
    first = messages[0].parts[0]
    return isinstance(first, TextPart) and first.text.startswith("You are Snow.")


def _last_user(messages: list[NeutralMessage]) -> str:
    for msg in reversed(messages):
        if msg.role == "user":
            return "".join(p.text for p in msg.parts if isinstance(p, TextPart))
    return ""


# ---- 1. Role YAML parsing, schema annotation, and Plan-mode rejection -----------


def test_role_isolation_validation_schema_and_plan_mode(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    tool_names = {"Glob", "Grep", "Read", "Write", "Edit", "Bash", "WebFetch", "WebSearch"}

    _write_role(cfg, "coder-wt", tools="*", isolation="worktree", description="Isolated coder")
    _write_role(
        cfg,
        "readonly-wt",
        tools=["Read", "Glob"],
        isolation="worktree",
        description="Readonly isolated",
    )
    _write_role(cfg, "bad-iso", tools=["Read"], isolation="container")

    roles = load_subagent_roles(cfg, tool_names)

    # Builtin roles default to isolation="none".
    for builtin in ("browser", "explore", "general"):
        assert roles.roles[builtin].isolation == "none"

    assert roles.roles["coder-wt"].isolation == "worktree"
    assert roles.roles["readonly-wt"].isolation == "worktree"

    # Invalid isolation rejected as subagent_role_invalid.
    with pytest.raises(SnowError) as bad_exc:
        roles.get("bad-iso")
    assert bad_exc.value.code == "subagent_role_invalid"

    # Schema annotates ONLY isolation=worktree roles.
    desc = roles.schema()["description"]
    assert "- coder-wt: Isolated coder [isolated worktree]" in desc
    assert "- readonly-wt: Readonly isolated [isolated worktree]" in desc
    assert "[isolated worktree]" not in [
        ln for ln in desc.splitlines() if ln.startswith("- general:")
    ][0]

    # Plan mode rejects ALL isolation=worktree roles — even read-only toolsets!
    planned = plan_roles(roles)
    assert "coder-wt" not in planned.roles
    assert "readonly-wt" not in planned.roles
    for rid in ("coder-wt", "readonly-wt"):
        with pytest.raises(SnowError) as plan_exc:
            planned.get(rid)
        assert plan_exc.value.code == "subagent_role_not_allowed"


# ---- 2. Concurrent isolated roles editing the same file + parent isolation ------


def test_concurrent_worktree_subagents_edit_same_file_and_isolate_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    _write_role(cfg, "worker-a", tools="*", isolation="worktree")
    _write_role(cfg, "worker-b", tools="*", isolation="worktree")

    # Also create a sibling worktree to verify child cannot write to origin OR sibling.
    sibling = ensure_worktree(repo, "sibling-wt", config_dir=cfg)

    parent_results: dict[str, dict[str, Any]] = {}
    child_seen_schemas: list[list[str]] = []

    def handle(messages: list[NeutralMessage], tools: list[dict[str, Any]]) -> list[Any]:
        res = _results(messages)
        if _is_parent(messages):
            if not res:
                return _calls([
                    ("s1", "Subagent", {"role": "worker-a", "task": "edit A"}),
                    ("s2", "Subagent", {"role": "worker-b", "task": "edit B"}),
                ])
            parent_results.update(res)
            return _reply("both finished")

        child_seen_schemas.append([t["name"] for t in tools])
        task = _last_user(messages)
        if not res:
            tag = "A" if "edit A" in task else "B"
            return _calls([
                (f"w_{tag}", "Write", {"file_path": "app.py", "content": f"VALUE = '{tag}'\n"}),
                (
                    f"orig_{tag}",
                    "Write",
                    {"file_path": str(repo / "app.py"), "content": "HACK\n"},
                ),
                (
                    f"sib_{tag}",
                    "Write",
                    {"file_path": str(sibling.context.worktree_path / "app.py"), "content": "H\n"},
                ),
            ])
        # Verify origin and sibling writes were both blocked!
        tag = "A" if "edit A" in task else "B"
        assert res[f"w_{tag}"]["ok"] is True
        assert res[f"orig_{tag}"]["error"]["code"] == "worktree_origin_write_blocked"
        assert res[f"sib_{tag}"]["error"]["code"] == "worktree_origin_write_blocked"
        return _reply(f"done {tag}")

    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle))
    tools = AgentTools(repo, config_dir=cfg, interactive=False)
    session = AgentSession(
        _entry(tmp_path), tools, primer=tools.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        async def _run() -> list[Any]:
            return [evt async for evt in session.run_turn("run two workers", "key")]

        events = asyncio.run(_run())
        finished = events[-1]
        assert isinstance(finished, TurnFinished)
        # Parent WorkspaceObserver MUST NOT count isolated subagent changes!
        assert finished.files == ()
        # Origin & sibling remained completely untouched!
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert (sibling.context.worktree_path / "app.py").read_text(encoding="utf-8") == (
            "VALUE = 1\n"
        )
        # Child never sees EnterWorktree.
        assert all(ENTER_WORKTREE_TOOL not in s for s in child_seen_schemas)

        # Both subagent worktrees preserved with distinct paths/branches and dirty=True.
        wt_a = parent_results["s1"]["data"]["worktree"]
        wt_b = parent_results["s2"]["data"]["worktree"]
        assert wt_a["isolated"] is True and wt_a["cleaned"] is False
        assert wt_b["isolated"] is True and wt_b["cleaned"] is False
        assert wt_a["path"] != wt_b["path"]
        assert wt_a["branch"].startswith("snow/sub/worker-a-")
        assert wt_b["branch"].startswith("snow/sub/worker-b-")
        assert wt_a["dirty"] is True and "app.py" in wt_a["changed_files"]
        assert wt_b["dirty"] is True and "app.py" in wt_b["changed_files"]
        assert (Path(wt_a["path"]) / "app.py").read_text(encoding="utf-8") == "VALUE = 'A'\n"
        assert (Path(wt_b["path"]) / "app.py").read_text(encoding="utf-8") == "VALUE = 'B'\n"

        # Both appear in list_worktrees and can be cleaned up via remove_worktree.
        listed_names = {item.meta.name for item in list_worktrees(repo, config_dir=cfg)}
        assert wt_a["name"] in listed_names and wt_b["name"] in listed_names
        assert remove_worktree(repo, wt_a["name"], force=True, delete_branch=True, config_dir=cfg)[
            "removed"
        ]
        assert remove_worktree(repo, wt_b["name"], force=True, delete_branch=True, config_dir=cfg)[
            "removed"
        ]
    finally:
        tools.close()


# ---- 3. Clean auto-delete vs committed preservation -----------------------------


def test_clean_subagent_worktree_auto_cleaned_and_committed_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    _write_role(cfg, "wt-role", tools="*", isolation="worktree")

    captured: dict[str, dict[str, Any]] = {}

    def handle(messages: list[NeutralMessage], _tools: list[dict[str, Any]]) -> list[Any]:
        res = _results(messages)
        if _is_parent(messages):
            if not res:
                return _calls([
                    ("clean1", "Subagent", {"role": "wt-role", "task": "clean task"}),
                    ("commit1", "Subagent", {"role": "wt-role", "task": "commit task"}),
                ])
            captured.update(res)
            return _reply("all done")

        task = _last_user(messages)
        if "clean task" in task:
            return _reply("no edits needed")
        if not res:
            return _calls([
                (
                    "b1",
                    "Bash",
                    {
                        "command": (
                            "echo committed > committed.txt && git add committed.txt"
                            " && git commit -m 'child commit'"
                        )
                    },
                )
            ])
        return _reply("committed")

    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle))
    tools = AgentTools(repo, config_dir=cfg, interactive=False)
    session = AgentSession(
        _entry(tmp_path), tools, primer=tools.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        asyncio.run(_drain(session.run_turn("run clean and commit", "key")))

        # Clean run: auto-deleted worktree + branch + metadata.
        wt_clean = captured["clean1"]["data"]["worktree"]
        assert wt_clean == {"isolated": True, "cleaned": True}

        # Ahead-commit run: preserved even though working tree is clean!
        wt_commit = captured["commit1"]["data"]["worktree"]
        assert wt_commit["isolated"] is True
        assert wt_commit["cleaned"] is False
        assert wt_commit["dirty"] is False
        assert wt_commit["ahead_commits"] == 1
        assert Path(wt_commit["path"]).is_dir()

        # Only the committed worktree remains listed; clean worktree and its branch are gone.
        listed = list_worktrees(repo, config_dir=cfg)
        assert [item.meta.name for item in listed] == [wt_commit["name"]]
        branches = _git(repo, "branch", "--list", "snow/sub/*").splitlines()
        assert len(branches) == 1 and wt_commit["branch"] in branches[0]
    finally:
        tools.close()


# ---- 4. Truncation preservation & background notification formatting ------------


def test_bounded_subagent_result_preserves_worktree_and_background_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt_meta = {
        "isolated": True,
        "cleaned": False,
        "name": "sub-12345678",
        "path": "/tmp/wt/sub-12345678",
        "branch": "snow/sub/worker-12345678",
        "base_commit": "abcdef123456",
        "dirty": True,
        "ahead_commits": 0,
        "changed_files": ["app.py"],
    }
    huge_reply = "X" * 20_000
    bounded = bounded_subagent_result(
        "worker", "sub-12345678", "completed", reply=huge_reply, worktree=wt_meta, limit=512
    )
    assert bounded["truncated"] is True
    assert bounded["data"]["worktree"] == wt_meta
    assert len(bounded["data"]["reply"]) < len(huge_reply)

    notif = SubagentNotification("sub-12345678", "worker", "completed", bounded, seq=1)
    text = format_background_notification(notif)
    assert "/tmp/wt/sub-12345678" in text
    assert "snow/sub/worker-12345678" in text
    assert "Worktree (preserved):" in text

    # Real background=True isolated subagent delivers worktree metadata in notification.
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    _write_role(cfg, "bg-wt", tools="*", isolation="worktree")
    bg_release = asyncio.Event()

    async def handle(messages: list[NeutralMessage], _tools: list[dict[str, Any]]) -> list[Any]:
        res = _results(messages)
        if _is_parent(messages):
            if not res:
                return _calls([
                    ("bg1", "Subagent", {"role": "bg-wt", "task": "bg edit", "background": True})
                ])
            return _reply("started bg")
        await bg_release.wait()
        if not res:
            return _calls([("w1", "Write", {"file_path": "bg.txt", "content": "bg\n"})])
        return _reply("bg finished")

    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle))
    tools = AgentTools(repo, config_dir=cfg, interactive=False)
    session = AgentSession(
        _entry(tmp_path), tools, primer=tools.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        async def _run_bg() -> str:
            await _drain(session.run_turn("launch bg", "key"))
            bg_release.set()
            while not tools.background.has_pending_deliveries:
                await asyncio.sleep(0.01)
            delivery = tools.background.pop_next_delivery()
            assert delivery is not None
            return format_background_notification(delivery)

        delivered_text = asyncio.run(_run_bg())
        assert "Worktree (preserved):" in delivered_text
        assert "snow/sub/bg-wt-" in delivered_text
        assert '"cleaned": false' in delivered_text
    finally:
        tools.close()


# ---- 5. Parent cancellation: clean auto-removed vs dirty preserved --------------


def test_cancelled_subagent_cleans_if_clean_and_preserves_if_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    _write_role(cfg, "c-wt", tools="*", isolation="worktree")

    # Case A: Clean subagent cancelled before any edit -> worktree auto-cleaned.
    started_clean = asyncio.Event()
    gate_clean = asyncio.Event()

    async def handle_clean(
        messages: list[NeutralMessage], _tools: list[dict[str, Any]]
    ) -> list[Any]:
        if _is_parent(messages):
            return _calls([("s1", "Subagent", {"role": "c-wt", "task": "clean slow"})])
        started_clean.set()
        await gate_clean.wait()
        return _reply("never")

    monkeypatch.setattr(
        agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle_clean)
    )
    tools_a = AgentTools(repo, config_dir=cfg, interactive=False)
    sess_a = AgentSession(
        _entry(tmp_path), tools_a, primer=tools_a.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        async def _cancel_clean() -> None:
            task = asyncio.create_task(_drain(sess_a.run_turn("go", "key")))
            await started_clean.wait()
            sess_a.cancel()
            gate_clean.set()
            evts = await task
            assert isinstance(evts[-1], TurnCancelled)

        asyncio.run(_cancel_clean())
        assert list_worktrees(repo, config_dir=cfg) == ()
        assert _git(repo, "branch", "--list", "snow/sub/*") == ""
    finally:
        tools_a.close()

    # Case B: Dirty subagent cancelled AFTER writing a file -> worktree preserved & reported!
    wrote_dirty = asyncio.Event()
    gate_dirty = asyncio.Event()

    async def handle_dirty(
        messages: list[NeutralMessage], _tools: list[dict[str, Any]]
    ) -> list[Any]:
        res = _results(messages)
        if _is_parent(messages):
            return _calls([("s1", "Subagent", {"role": "c-wt", "task": "dirty slow"})])
        if not res:
            return _calls([("w1", "Write", {"file_path": "partial.txt", "content": "wip\n"})])
        wrote_dirty.set()
        await gate_dirty.wait()
        return _reply("never")

    monkeypatch.setattr(
        agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle_dirty)
    )
    tools_b = AgentTools(repo, config_dir=cfg, interactive=False)
    sess_b = AgentSession(
        _entry(tmp_path), tools_b, primer=tools_b.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        async def _cancel_dirty() -> None:
            task = asyncio.create_task(_drain(sess_b.run_turn("go", "key")))
            await wrote_dirty.wait()
            sess_b.cancel()
            gate_dirty.set()
            evts = await task
            assert isinstance(evts[-1], TurnCancelled)

        asyncio.run(_cancel_dirty())
        preserved = list_worktrees(repo, config_dir=cfg)
        assert len(preserved) == 1
        assert preserved[0].dirty is True
        assert "partial.txt" in preserved[0].changed_files
    finally:
        tools_b.close()


# ---- 6. Non-git workspace returns worktree_not_git ------------------------------


def test_isolated_subagent_in_non_git_workspace_returns_worktree_not_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "not_git"
    plain.mkdir()
    cfg = tmp_path / "cfg"
    _write_role(cfg, "wt-only", tools="*", isolation="worktree")

    captured: dict[str, dict[str, Any]] = {}

    def handle(messages: list[NeutralMessage], _tools: list[dict[str, Any]]) -> list[Any]:
        res = _results(messages)
        if not res:
            return _calls([("s1", "Subagent", {"role": "wt-only", "task": "do work"})])
        captured.update(res)
        return _reply("reported error")

    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle))
    tools = AgentTools(plain, config_dir=cfg, interactive=False)
    session = AgentSession(
        _entry(tmp_path), tools, primer=tools.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        asyncio.run(_drain(session.run_turn("try isolated in plain dir", "key")))
        assert captured["s1"]["ok"] is False
        assert captured["s1"]["error"]["code"] == "worktree_not_git"
        assert not (cfg / "worktrees").exists()
    finally:
        tools.close()


def test_plan_mode_blocks_isolated_subagent_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    _write_role(cfg, "ro-wt", tools=["Read"], isolation="worktree")

    captured: dict[str, dict[str, Any]] = {}

    def handle(messages: list[NeutralMessage], _tools: list[dict[str, Any]]) -> list[Any]:
        res = _results(messages)
        if not res:
            return _calls([("s1", "Subagent", {"role": "ro-wt", "task": "read"})])
        captured.update(res)
        return _reply("blocked")

    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, _sid=None: _RouterAdapter(handle))
    tools = AgentTools(repo, config_dir=cfg, interactive=False, mode=PLAN)
    session = AgentSession(
        _entry(tmp_path), tools, primer=tools.primer(), system_prompt=DEFAULT_SYSTEM_PROMPT
    )
    try:
        asyncio.run(_drain(session.run_turn("try in plan", "key")))
        assert captured["s1"]["ok"] is False
        assert captured["s1"]["error"]["code"] == "subagent_role_not_allowed"
        assert list_worktrees(repo, config_dir=cfg) == ()
    finally:
        tools.close()


async def _drain(stream: Any) -> list[Any]:
    return [evt async for evt in stream]
