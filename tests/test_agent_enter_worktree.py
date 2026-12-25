"""Tests for EnterWorktree tool exposure, pre-checks, batch holds, and runtime dispatch."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from _agent_worktree import calls, git, init_repo, runtime, script_model, submit, write_models_yaml
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_goal import GoalBudget, GoalCriteria
from snow_agent.core.agent_plan import AUTO, PLAN
from snow_agent.core.agent_runtime import (
    InteractionRequested,
    InteractionResolved,
    RuntimeEvent,
    RuntimeNote,
    WorktreeChanged,
)
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_worktree import ENTER_WORKTREE_TOOL, ensure_worktree
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    TextPart,
)
from test_agent_plan import names, results


def test_enter_worktree_exposure_matrix_and_prechecks(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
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


@contextmanager
def _decision(tmp_path: Path, repo: Path, status: str = "approved", *, before_answer=None):
    events: list[RuntimeEvent] = []

    def respond(event: RuntimeEvent) -> None:
        events.append(event)
        if isinstance(event, InteractionRequested) and event.request.tool == ENTER_WORKTREE_TOOL:
            if before_answer:
                before_answer()
            answer = {"approved": False, "status": status}
            if status == "approved":
                answer = {"approved": True, "name": event.request.worktree["name"]}
            rt.respond_interaction(event.request.id, answer)

    with runtime(write_models_yaml(tmp_path), SessionStore(tmp_path / "cfg"), repo) as rt:
        unsubscribe = rt.subscribe(respond)
        try:
            yield rt, events
        finally:
            unsubscribe()


def test_enter_worktree_approved_holds_all_remaining_batch_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / "README.md").write_text("dirty-origin-change\n", encoding="utf-8")
    requests = script_model(
        monkeypatch,
        calls(
            ("c1", ENTER_WORKTREE_TOOL, {"name": "feat-tool", "reason": "User requested worktree"}),
            ("c2", "Read", {"file_path": "README.md"}),
            ("c3", "Write", {"file_path": "after_enter.txt", "content": "should not run yet\n"}),
        ),
        calls(
            ("c4", "Write", {"file_path": "in_wt.txt", "content": "inside worktree\n"}),
        ),
        "done in worktree",
    )

    with _decision(tmp_path, repo) as (rt, events):
        outcome = asyncio.run(submit(rt, "Please use a worktree to create in_wt.txt"))
        assert outcome.ok is True
        assert outcome.reply == "done in worktree"
        seen_req = [e for e in events if isinstance(e, InteractionRequested)]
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
        res_after_batch1 = results(requests[1][0])
        assert res_after_batch1["c1"]["ok"] is True
        assert res_after_batch1["c1"]["data"]["status"] == "entered"
        assert "Uncommitted changes" in res_after_batch1["c1"]["data"]["note"]
        assert res_after_batch1["c2"]["error"]["code"] == "worktree_switched"
        assert res_after_batch1["c3"]["error"]["code"] == "worktree_switched"

        # Request 2 saw refreshed worktree primer and no longer exposes EnterWorktree.
        primer2 = "".join(
            p.text for p in requests[1][0][1].parts if isinstance(p, TextPart)
        )
        assert "Worktree (isolated):" in primer2
        assert ENTER_WORKTREE_TOOL in names(requests[0][1])
        assert ENTER_WORKTREE_TOOL not in names(requests[1][1])

        # c3 never ran; c4 wrote inside worktree and left origin untouched.
        assert not (repo / "after_enter.txt").exists()
        assert not (rt.worktree.worktree_path / "after_enter.txt").exists()
        assert not (repo / "in_wt.txt").exists()
        assert (rt.worktree.worktree_path / "in_wt.txt").read_text(encoding="utf-8") == (
            "inside worktree\n"
        )


@pytest.mark.parametrize("status", ["rejected", "cancelled"])
def test_enter_worktree_rejected_or_cancelled_holds_effects_and_leaves_git_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    repo = init_repo(tmp_path / "repo")
    requests = script_model(
        monkeypatch,
        calls(
            ("c1", ENTER_WORKTREE_TOOL, {"name": f"declined-{status}", "reason": "Try wt"}),
            ("c2", "Read", {"file_path": "README.md"}),
            ("c3", "Write", {"file_path": "origin_mutation.txt", "content": "MUST NOT WRITE\n"}),
        ),
        "stayed in origin",
    )

    with _decision(tmp_path, repo, status) as (rt, _):
        asyncio.run(submit(rt, "try worktree"))
        assert rt.worktree is None
        assert rt.cwd == repo
        assert git(repo, "branch", "--list", f"snow/wt/declined-{status}") == ""
        assert not (repo / "origin_mutation.txt").exists()

        res = results(requests[1][0])
        assert res["c1"]["ok"] is True
        assert res["c1"]["data"]["approved"] is False
        assert res["c1"]["data"]["status"] == status
        # Read was allowed while mutating Write was skipped with worktree_rejected.
        assert res["c2"]["ok"] is True
        assert res["c3"]["ok"] is False
        assert res["c3"]["error"]["code"] == "worktree_rejected"


def test_enter_worktree_creation_failure_returns_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    requests = script_model(
        monkeypatch,
        calls(
            ("c1", ENTER_WORKTREE_TOOL, {"name": "race-wt", "reason": "Create worktree"}),
            ("c2", "Write", {"file_path": "should_skip.txt", "content": "nope\n"}),
        ),
        "handled error",
    )

    def create_conflict():
        git(repo, "branch", "snow/wt/race-wt")

    with _decision(tmp_path, repo, before_answer=create_conflict) as (rt, events):
        asyncio.run(submit(rt, "enter race-wt"))
        notes = [e for e in events if isinstance(e, RuntimeNote)]
        assert rt.worktree is None
        assert not (repo / "should_skip.txt").exists()
        assert any(n.level == "error" and "worktree_branch_exists" in n.message for n in notes)
        res = results(requests[1][0])
        assert res["c1"]["ok"] is False
        assert res["c1"]["error"]["code"] == "worktree_branch_exists"
        assert res["c2"]["error"]["code"] == "worktree_rejected"


def test_post_approval_turn_failure_keeps_entered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    script_model(
        monkeypatch,
        calls(
            ("c1", ENTER_WORKTREE_TOOL, {"name": "keep-on-fail", "reason": "Isolate task"}),
        ),
        SnowError("model_request_failed", "simulated network drop"),
    )

    with _decision(tmp_path, repo) as (rt, _):
        outcome = asyncio.run(submit(rt, "enter keep-on-fail"))
        assert outcome.ok is False
        assert outcome.error is not None and outcome.error.code == "model_request_failed"
        # Turn failed and rolled back history, yet the completed worktree switch remains active.
        assert rt.worktree is not None and rt.worktree.name == "keep-on-fail"
        assert rt.cwd == rt.worktree.worktree_path
        assert rt.worktree.worktree_path.is_dir()


def test_oneshot_hides_enter_worktree_and_goal_blocks_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    requests = script_model(monkeypatch, "oneshot ok")

    with runtime(models_yaml, store, repo, interactive=False) as rt_one:
        asyncio.run(submit(rt_one, "hi"))
        assert ENTER_WORKTREE_TOOL not in names(requests[0][1])

    # Interactive runtime with paused Goal blocks EnterWorktree pre-check without opening a card.
    tools = AgentTools(repo, config_dir=cfg_dir, model_config_path=models_yaml, interactive=True)
    with closing(tools), runtime(models_yaml, store, repo, tools=tools) as rt_goal:
        cards: list[InteractionRequested] = []
        rt_goal.subscribe(
            lambda e: cards.append(e) if isinstance(e, InteractionRequested) else None
        )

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
