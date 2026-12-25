"""Stage 3 tests for EnterWorktree tool exposure, pre-checks, batch holds, and runtime dispatch."""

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
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_goal import GoalBudget, GoalCriteria
from snow_agent.core.agent_plan import AUTO, PLAN
from snow_agent.core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    ONESHOT_CAPABILITIES,
    AgentRuntime,
    InteractionRequested,
    InteractionResolved,
    RuntimeEvent,
    RuntimeNote,
    RuntimeSpec,
    WorktreeChanged,
)
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_worktree import ENTER_WORKTREE_TOOL, ensure_worktree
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
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path.resolve()


def _write_models_yaml(tmp_path: Path) -> Path:
    key = tmp_path / "k.env"
    key.write_text("fake-key\n", encoding="utf-8")
    doc = {
        "default_model": "m1",
        "models": [
            {
                "id": "m1",
                "provider": "openai",
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "model": "gpt-test",
                "api_key_file": key.name,
            }
        ],
    }
    cfg = tmp_path / "models.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return cfg


class _ScriptedAdapter:
    def __init__(self, scripts: list[Any]) -> None:
        self._scripts = list(scripts)
        self.seen_messages: list[list[NeutralMessage]] = []
        self.seen_tool_names: list[list[str]] = []

    async def stream(
        self, messages: list[NeutralMessage], tools: list[dict[str, Any]], api_key: str, **_kw: Any
    ) -> AsyncIterator[Any]:
        del api_key
        self.seen_messages.append(list(messages))
        self.seen_tool_names.append([t["name"] for t in tools])
        item = self._scripts.pop(0) if self._scripts else _reply("ok")
        if isinstance(item, Exception):
            raise item
        for event in item:
            yield event


def _reply(text: str) -> list[Any]:
    return [
        AdapterTextDelta(text),
        AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
        StreamDone(),
    ]


def _batch_calls(calls: list[tuple[str, str, dict[str, Any]]]) -> list[Any]:
    events: list[Any] = []
    parts: list[ToolCallPart] = []
    for call_id, name, args in calls:
        events.append(AdapterToolCall(call_id=call_id, name=name, arguments=args))
        parts.append(ToolCallPart(call_id, name, args, json.dumps(args)))
    events.append(AssistantDone(NeutralMessage("assistant", tuple(parts))))
    events.append(StreamDone())
    return events


def _tool_results(messages: list[NeutralMessage]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for msg in messages:
        for part in msg.parts:
            if isinstance(part, ToolResultPart):
                out[part.call_id] = json.loads(part.content)
    return out


# ---- 1. Exposure matrix & pre-checks without opening a card ---------------------


def test_enter_worktree_exposure_matrix_and_prechecks(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    non_git = tmp_path / "plain"
    non_git.mkdir()
    cfg_dir = tmp_path / "cfg"

    # Non-interactive (agent run): never exposed, execute returns unknown_tool.
    run_tools = AgentTools(repo, config_dir=cfg_dir, interactive=False)
    assert ENTER_WORKTREE_TOOL not in [s["name"] for s in run_tools.schemas()]
    assert not run_tools.allows(ENTER_WORKTREE_TOOL)
    assert run_tools.execute(ENTER_WORKTREE_TOOL, {"reason": "test"})["error"]["code"] == (
        "unknown_tool"
    )
    run_tools.close()

    # Interactive Auto mode without attached host: not exposed yet.
    tools = AgentTools(repo, config_dir=cfg_dir, interactive=True)
    assert tools.interaction is not None
    assert ENTER_WORKTREE_TOOL not in [s["name"] for s in tools.schemas()]

    seen_cards: list[Any] = []
    tools.interaction.bind(seen_cards.append)
    assert ENTER_WORKTREE_TOOL in [s["name"] for s in tools.schemas()]
    assert tools.allows(ENTER_WORKTREE_TOOL)

    # Subagent never sees EnterWorktree.
    sub = tools.for_subagent(None)
    assert ENTER_WORKTREE_TOOL not in [s["name"] for s in sub.schemas()]
    sub.close()

    # Plan mode hides EnterWorktree and returns tool_not_allowed.
    tools.set_mode(PLAN)
    assert ENTER_WORKTREE_TOOL not in [s["name"] for s in tools.schemas()]
    assert tools.execute(ENTER_WORKTREE_TOOL, {"reason": "test"})["error"]["code"] == (
        "tool_not_allowed"
    )
    assert seen_cards == []
    tools.set_mode(AUTO)

    # Pre-check 1: invalid params -> no card.
    bad = tools.execute(ENTER_WORKTREE_TOOL, {"reason": ""})
    assert bad["ok"] is False and bad["error"]["code"] == "invalid_params"
    assert seen_cards == []

    # Pre-check 2: runtime switch blocker -> no card.
    tools.set_worktree_switch_blocker(lambda: "Goal is active.")
    blocked = tools.execute(ENTER_WORKTREE_TOOL, {"reason": "need wt"})
    assert blocked["ok"] is False and blocked["error"]["code"] == "worktree_switch_blocked"
    assert seen_cards == []
    tools.set_worktree_switch_blocker(None)

    # Pre-check 3: active background command -> no card.
    bg = tools.execute("Bash", {"command": "sleep 30", "background": True})
    assert bg["ok"] is True
    try:
        blocked_bg = tools.execute(ENTER_WORKTREE_TOOL, {"reason": "need wt"})
        assert blocked_bg["error"]["code"] == "worktree_switch_blocked"
        assert seen_cards == []
    finally:
        tools.background.stop_command(bg["data"]["command_id"], by_user=True)
        tools.background.terminate_all(reset=True)

    # Pre-check 4: non-git directory -> worktree_not_git, no card.
    tools.rebind_workspace(non_git, worktree=None)
    ng = tools.execute(ENTER_WORKTREE_TOOL, {"reason": "need wt"})
    assert ng["ok"] is False and ng["error"]["code"] == "worktree_not_git"
    assert seen_cards == []

    # Pre-check 5: already inside a managed worktree -> hidden & worktree_already_active.
    wt = ensure_worktree(repo, "already-in", config_dir=cfg_dir)
    tools.rebind_workspace(wt.effective_cwd, worktree=wt.context)
    assert ENTER_WORKTREE_TOOL not in [s["name"] for s in tools.schemas()]
    already = tools.execute(ENTER_WORKTREE_TOOL, {"reason": "again"})
    assert already["ok"] is False and already["error"]["code"] == "worktree_already_active"
    assert seen_cards == []
    tools.close()


# ---- 2. Approved EnterWorktree -> hold-ALL batch -> next request in worktree ----


def test_enter_worktree_approved_holds_all_remaining_batch_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "README.md").write_text("dirty-origin-change\n", encoding="utf-8")
    cfg_dir = tmp_path / "cfg"
    models_yaml = _write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    adapter = _ScriptedAdapter([
        _batch_calls([
            ("c1", ENTER_WORKTREE_TOOL, {"name": "feat-tool", "reason": "User requested worktree"}),
            ("c2", "Read", {"file_path": "README.md"}),
            ("c3", "Write", {"file_path": "after_enter.txt", "content": "should not run yet\n"}),
        ]),
        _batch_calls([
            ("c4", "Write", {"file_path": "in_wt.txt", "content": "inside worktree\n"}),
        ]),
        _reply("done in worktree"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, _sid=None: adapter)

    rt = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            store=store,
        )
    )
    events: list[RuntimeEvent] = []
    seen_req: list[InteractionRequested] = []

    def _on_event(evt: RuntimeEvent) -> None:
        events.append(evt)
        if isinstance(evt, InteractionRequested) and evt.request.tool == ENTER_WORKTREE_TOOL:
            seen_req.append(evt)
            rt.respond_interaction(
                evt.request.id,
                {"approved": True, "name": evt.request.worktree["name"]},
            )

    unsub = rt.subscribe(_on_event)
    try:
        async def _run() -> None:
            rt.submit("Please use a worktree to create in_wt.txt")
            outcome = await rt.wait_for_completion()
            assert outcome.ok is True
            assert outcome.reply == "done in worktree"

        asyncio.run(_run())

        assert len(seen_req) == 1
        preview = seen_req[0].request.worktree
        assert preview is not None
        assert preview["name"] == "feat-tool"
        assert preview["branch"] == "snow/wt/feat-tool"
        assert preview["dirty_origin"] is True
        assert preview["reason"] == "User requested worktree"
        assert preview["short_commit"] == preview["base_short"]
        assert preview["exists"] is False

        # Runtime switched in-place into the worktree and emitted events.
        assert rt.worktree is not None and rt.worktree.name == "feat-tool"
        assert any(isinstance(e, WorktreeChanged) and e.action == "entered" for e in events)
        assert any(
            isinstance(e, InteractionResolved) and e.tool == ENTER_WORKTREE_TOOL for e in events
        )

        # In request 2 (right after batch 1), c1 entered and BOTH c2 (Read) and c3 (Write)
        # were held with worktree_switched!
        res_after_batch1 = _tool_results(adapter.seen_messages[1])
        assert res_after_batch1["c1"]["ok"] is True
        assert res_after_batch1["c1"]["data"]["status"] == "entered"
        assert "Uncommitted changes" in res_after_batch1["c1"]["data"]["note"]
        assert res_after_batch1["c2"]["error"]["code"] == "worktree_switched"
        assert res_after_batch1["c3"]["error"]["code"] == "worktree_switched"

        # Request 2 saw refreshed worktree primer and no longer exposes EnterWorktree.
        primer2 = "".join(
            p.text for p in adapter.seen_messages[1][1].parts if isinstance(p, TextPart)
        )
        assert "Worktree (isolated):" in primer2
        assert ENTER_WORKTREE_TOOL in adapter.seen_tool_names[0]
        assert ENTER_WORKTREE_TOOL not in adapter.seen_tool_names[1]

        # c3 never ran; c4 wrote inside worktree and left origin untouched.
        assert not (repo / "after_enter.txt").exists()
        assert not (rt.worktree.worktree_path / "after_enter.txt").exists()
        assert not (repo / "in_wt.txt").exists()
        assert (rt.worktree.worktree_path / "in_wt.txt").read_text(encoding="utf-8") == (
            "inside worktree\n"
        )
    finally:
        unsub()
        rt.close_sync()


# ---- 3. Rejected / cancelled EnterWorktree -> no git writes & hold-_EFFECTS -----


@pytest.mark.parametrize("status", ["rejected", "cancelled"])
def test_enter_worktree_rejected_or_cancelled_holds_effects_and_leaves_git_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = _write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    adapter = _ScriptedAdapter([
        _batch_calls([
            ("c1", ENTER_WORKTREE_TOOL, {"name": f"declined-{status}", "reason": "Try wt"}),
            ("c2", "Read", {"file_path": "README.md"}),
            ("c3", "Write", {"file_path": "origin_mutation.txt", "content": "MUST NOT WRITE\n"}),
        ]),
        _reply("stayed in origin"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, _sid=None: adapter)

    rt = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            store=store,
        )
    )

    def _on_event(evt: RuntimeEvent) -> None:
        if isinstance(evt, InteractionRequested) and evt.request.tool == ENTER_WORKTREE_TOOL:
            rt.respond_interaction(evt.request.id, {"approved": False, "status": status})

    unsub = rt.subscribe(_on_event)
    try:
        asyncio.run(_submit_and_wait(rt, "try worktree"))
        assert rt.worktree is None
        assert rt.cwd == repo
        assert _git(repo, "branch", "--list", f"snow/wt/declined-{status}") == ""
        assert not (repo / "origin_mutation.txt").exists()

        res = _tool_results(adapter.seen_messages[1])
        assert res["c1"]["ok"] is True
        assert res["c1"]["data"]["approved"] is False
        assert res["c1"]["data"]["status"] == status
        # Read was allowed while mutating Write was skipped with worktree_rejected.
        assert res["c2"]["ok"] is True
        assert res["c3"]["ok"] is False
        assert res["c3"]["error"]["code"] == "worktree_rejected"
    finally:
        unsub()
        rt.close_sync()


# ---- 4. Creation failure during enter_for_tool emits error note gracefully ------


def test_enter_worktree_creation_failure_returns_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = _write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    adapter = _ScriptedAdapter([
        _batch_calls([
            ("c1", ENTER_WORKTREE_TOOL, {"name": "race-wt", "reason": "Create worktree"}),
            ("c2", "Write", {"file_path": "should_skip.txt", "content": "nope\n"}),
        ]),
        _reply("handled error"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, _sid=None: adapter)

    rt = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            store=store,
        )
    )
    notes: list[RuntimeNote] = []

    def _on_event(evt: RuntimeEvent) -> None:
        if isinstance(evt, RuntimeNote):
            notes.append(evt)
        if isinstance(evt, InteractionRequested) and evt.request.tool == ENTER_WORKTREE_TOOL:
            # Create the branch right before approval so enter_for_tool hits worktree_branch_exists.
            _git(repo, "branch", "snow/wt/race-wt")
            rt.respond_interaction(evt.request.id, {"approved": True, "name": "race-wt"})

    unsub = rt.subscribe(_on_event)
    try:
        asyncio.run(_submit_and_wait(rt, "enter race-wt"))
        assert rt.worktree is None
        assert not (repo / "should_skip.txt").exists()
        assert any(n.level == "error" and "worktree_branch_exists" in n.message for n in notes)
        res = _tool_results(adapter.seen_messages[1])
        assert res["c1"]["ok"] is False
        assert res["c1"]["error"]["code"] == "worktree_branch_exists"
        assert res["c2"]["error"]["code"] == "worktree_rejected"
    finally:
        unsub()
        rt.close_sync()


# ---- 5. Post-approval turn failure rolls back history but keeps worktree --------


def test_post_approval_turn_failure_keeps_entered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = _write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    adapter = _ScriptedAdapter([
        _batch_calls([
            ("c1", ENTER_WORKTREE_TOOL, {"name": "keep-on-fail", "reason": "Isolate task"}),
        ]),
        SnowError("model_request_failed", "simulated network drop"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, _sid=None: adapter)

    rt = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            store=store,
        )
    )

    def _on_event(evt: RuntimeEvent) -> None:
        if isinstance(evt, InteractionRequested) and evt.request.tool == ENTER_WORKTREE_TOOL:
            rt.respond_interaction(evt.request.id, {"approved": True, "name": "keep-on-fail"})

    unsub = rt.subscribe(_on_event)
    try:
        outcome = asyncio.run(_submit_and_wait(rt, "enter keep-on-fail"))
        assert outcome.ok is False
        assert outcome.error is not None and outcome.error.code == "model_request_failed"
        # Turn failed and rolled back history, yet the completed worktree switch remains active.
        assert rt.worktree is not None and rt.worktree.name == "keep-on-fail"
        assert rt.cwd == rt.worktree.worktree_path
        assert rt.worktree.worktree_path.is_dir()
    finally:
        unsub()
        rt.close_sync()


# ---- 6. One-shot runtime never exposes EnterWorktree; Goal blocks it ------------


def test_oneshot_hides_enter_worktree_and_goal_blocks_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = _write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    adapter = _ScriptedAdapter([_reply("oneshot ok")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, _sid=None: adapter)

    rt_one = AgentRuntime.open(
        RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            store=store,
        )
    )
    try:
        asyncio.run(_submit_and_wait(rt_one, "hi"))
        assert ENTER_WORKTREE_TOOL not in adapter.seen_tool_names[0]
    finally:
        rt_one.close_sync()

    # Interactive runtime with paused Goal blocks EnterWorktree pre-check without opening a card.
    tools = AgentTools(repo, config_dir=cfg_dir, model_config_path=models_yaml, interactive=True)
    rt_goal = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            config_path=models_yaml,
            cwd=repo,
            tools=tools,
            store=store,
        )
    )
    cards: list[InteractionRequested] = []
    unsub = rt_goal.subscribe(
        lambda e: cards.append(e) if isinstance(e, InteractionRequested) else None
    )
    try:
        async def _pause_goal() -> None:
            rt_goal.start_goal(
                "check", criteria=GoalCriteria(checks=("true",)), budget=GoalBudget(max_rounds=1)
            )
            rt_goal.stop()
            await rt_goal.wait_for_completion()

        asyncio.run(_pause_goal())
        res = tools.execute(ENTER_WORKTREE_TOOL, {"reason": "blocked by goal"})
        assert res["ok"] is False and res["error"]["code"] == "worktree_switch_blocked"
        assert cards == []
    finally:
        unsub()
        rt_goal.close_sync()
        tools.close()


async def _submit_and_wait(rt: AgentRuntime, prompt: str) -> Any:
    rt.submit(prompt)
    return await rt.wait_for_completion()
