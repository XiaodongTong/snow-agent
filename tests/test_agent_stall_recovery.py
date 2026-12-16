"""Autonomous self-correction, bounded replanning, background wait & blocked reports.

Verifies every acceptance criterion for post-stall / off-goal autonomous recovery:
1. Sufficient evidence during stall/off-goal drift delivers strictly from evidence
   and stops expanding search scope.
2. Small missing key evidence narrows strictly to that gap: fills and delivers, or
   stops with a blocked report explaining what is missing (never a fake completion).
3. Ineffective direction triggers bounded hypothesis switch / replan; exhausting
   the replan cap stops with confirmed facts, unresolved questions, abandoned
   directions and blocking reason, retaining paired history for follow-up input.
4. Required running background work waits without delivering early or stalling.
5. Continuous brand-new unrelated reads at plateaued high cost (not rising >=50%)
   still trigger recovery and converge to delivery or stop in bounded steps.
6. Effective high-cost long reviews are NOT cut short; rising cost without
   verifiable conclusion still stops once recovery is exhausted.
7. Mid-turn user steer overrides autonomous recovery/delivery and executes first.
8. Interactive Goal pauses without running verification when recovery exhausts
   with no deliverable conclusion, and resumes cleanly afterwards.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from snow_agent.core import agent_loop
from snow_agent.core.agent_events import (
    BackgroundNotificationDelivered,
    SteerInjected,
    ToolCallFinished,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_goal import (
    STOP_TURN_FAILED,
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
)
from snow_agent.core.agent_goal_verify import GoalRunner
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.model_messages import StreamDone, TokenUsage, ToolCall
from test_agent_goal_assess import (
    ORDER_GOAL,
    AssessingAdapter,
    _judge_reply,
    _make_assessing_session,
    _seed_order_repo,
)
from test_agent_loop import OPENAI_ENTRY, FakeAdapter, _collect, _final, _tool_request


def _accept() -> list[Any]:
    return _judge_reply({
        "step_relation": "advancing",
        "evidence_sufficient": True,
        "answer_complete": True,
        "new_findings": [],
        "new_eliminated_hypotheses": [],
        "missing_evidence": [],
        "next_action": "accept",
        "recovery_action": "deliver",
        "focus": "",
    })


# ---- 1 & 2: Narrow to small gap -> fill & deliver OR stop blocked --------------------


def test_narrow_recovery_fills_missing_gap_and_delivers(tmp_path: Path, monkeypatch) -> None:
    _seed_order_repo(tmp_path)
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "order_submit.py"})),
            _tool_request(ToolCall("2", "Read", {"file_path": "payment.py"})),
            _tool_request(ToolCall("3", "Read", {"file_path": "inventory.py"})),
            # After narrow directive, model inspects ONLY the missing file order_lock.py.
            _tool_request(ToolCall("4", "Read", {"file_path": "order_lock.py"})),
            _final("根因：order_submit.py 未调用 order_lock.py:check_idempotency；建议接入幂等校验。"),
        ],
        judgments=[
            # Batch 2 (payment.py): off-goal, 1 missing gap
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": ["order_submit.py inserts orders directly [msg:2]"],
                "missing_evidence": ["Check order_lock.py for idempotency helper"],
                "next_action": "investigate",
                "recovery_action": "continue",
                "focus": "Read order_lock.py.",
            }),
            # Batch 3 (inventory.py): off_goal warning -> formal narrow recovery
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Check order_lock.py for idempotency helper"],
                "next_action": "investigate",
                "recovery_action": "narrow",
                "focus": "Read order_lock.py only.",
            }),
            # Batch 4 (order_lock.py): strategy changed, gap closed -> deliver!
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": ["order_lock.py:check_idempotency is never called [msg:8]"],
                "missing_evidence": [],
                "next_action": "deliver",
                "recovery_action": "deliver",
                "strategy_changed": True,
                "focus": "Deliver root cause and fix recommendation now.",
            }),
            _accept(),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert "[Recovery 1/3: narrow]" in adapter.requests[3]["history"][-1]["content"]
    assert "order_lock.py" in adapter.requests[3]["history"][-1]["content"]
    # Forced delivery right after gap closed -> no more tool expansion.
    assert adapter.requests[4]["tools"] == []


def test_narrow_recovery_cannot_verify_gap_stops_blocked_not_finished(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    session, _ = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "order_submit.py"})),
            _tool_request(ToolCall("2", "Read", {"file_path": "payment.py"})),
            _tool_request(ToolCall("3", "Read", {"file_path": "missing_prod.log"})),
        ],
        judgments=[
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": ["order_submit.py has no idempotency check [msg:2]"],
                "missing_evidence": ["Verify gateway retry behavior in missing_prod.log"],
                "next_action": "investigate",
                "recovery_action": "narrow",
                "focus": "Read missing_prod.log.",
            }),
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["missing_prod.log does not exist in workspace"],
                "next_action": "investigate",
                "recovery_action": "blocked",
                "blocking_reason": "Gateway retry log is absent locally and cannot be verified.",
                "focus": "Explain confirmed facts and the missing log.",
            }),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.stall_reason == "blocked_no_direction"
    assert stopped.blocked is not None
    assert any("order_submit.py" in f for f in stopped.blocked.confirmed_facts)
    assert any("missing_prod.log" in q for q in stopped.blocked.open_questions)
    assert "Gateway retry log" in stopped.blocked.blocking_reason
    assert "Blocked (not a completed conclusion)" in stopped.message
    assert not session.progress_snapshot.can_finish


# ---- 3: Bounded replanning (switch hypothesis -> succeed OR exhaust & explain) --------


def test_replan_switches_hypothesis_and_succeeds(tmp_path: Path, monkeypatch) -> None:
    _seed_order_repo(tmp_path)
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(ToolCall("1", "Grep", {"pattern": "debounce"})),
            _tool_request(ToolCall("2", "Grep", {"pattern": "debounce_btn"})),
            # 3rd empty search / off-goal -> replan to backend idempotency hypothesis
            _tool_request(ToolCall("3", "Grep", {"pattern": "submit_click"})),
            # Model switches hypothesis and reads backend order_submit.py + order_lock.py
            _tool_request(
                ToolCall("4", "Read", {"file_path": "order_submit.py"}),
                ToolCall("5", "Read", {"file_path": "order_lock.py"}),
            ),
            _final("根因：后端 order_submit.py 未接入 order_lock.py 的幂等校验；建议补充幂等键与唯一约束。"),
        ],
        judgments=[
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Locate order submission handler"],
                "next_action": "investigate",
                "recovery_action": "continue",
            }),
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Check backend order submission idempotency"],
                "next_action": "investigate",
                "recovery_action": "replan",
                "abandoned_direction": "Frontend button debounce search",
                "next_hypothesis": "Backend order submission lacks idempotency check",
                "focus": "Read order_submit.py and order_lock.py.",
            }),
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": ["order_submit.py skips order_lock.check_idempotency [msg:8]"],
                "missing_evidence": [],
                "next_action": "deliver",
                "recovery_action": "deliver",
                "strategy_changed": True,
                "focus": "Deliver conclusion now.",
            }),
            _accept(),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    replan_prompt = adapter.requests[3]["history"][-1]["content"]
    assert "[Recovery replan 1/2]" in replan_prompt
    assert "Frontend button debounce search" in replan_prompt
    assert "Backend order submission lacks idempotency check" in replan_prompt
    assert adapter.requests[4]["tools"] == []


def test_replan_limit_stops_with_facts_questions_and_retains_history(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "order_routes.py"})),
            _tool_request(ToolCall("2", "Grep", {"pattern": "hyp1"})),
            _tool_request(ToolCall("3", "Grep", {"pattern": "hyp2"})),
            _tool_request(ToolCall("4", "Grep", {"pattern": "hyp3"})),
        ],
        judgments=[
            # Replan 1/2
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": ["order_routes.py delegates to create_order [msg:2]"],
                "missing_evidence": ["Root cause of duplicate insert"],
                "next_action": "investigate",
                "recovery_action": "replan",
                "abandoned_direction": "Hypothesis 1 (frontend)",
                "next_hypothesis": "Hypothesis 2 (queue retry)",
                "focus": "Inspect queue retry.",
            }),
            # Replan 2/2
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Root cause of duplicate insert"],
                "next_action": "investigate",
                "recovery_action": "replan",
                "abandoned_direction": "Hypothesis 2 (queue retry)",
                "next_hypothesis": "Hypothesis 3 (DB trigger)",
                "focus": "Inspect DB trigger.",
            }),
            # 3rd replan requested -> exceeds MAX_REPLANS (2) -> stops with blocked report!
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Root cause of duplicate insert"],
                "next_action": "investigate",
                "recovery_action": "replan",
                "abandoned_direction": "Hypothesis 3 (DB trigger)",
                "next_hypothesis": "Hypothesis 4 (cache)",
                "focus": "Inspect cache.",
            }),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.stall_reason == "recovery_exhausted"
    assert stopped.blocked is not None
    assert any("order_routes.py" in item for item in stopped.blocked.confirmed_facts)
    assert any("duplicate insert" in item for item in stopped.blocked.open_questions)
    assert "Hypothesis 1 (frontend)" in stopped.blocked.abandoned_directions
    assert "Hypothesis 2 (queue retry)" in stopped.blocked.abandoned_directions
    assert len(adapter.requests) == 4
    # Paired history retained and new input continues seamlessly.
    retained = len(session.conversation_history)
    assert session.conversation_history[-1].role == "tool"
    adapter.script[:] = [_final("Continued with user clue.")]
    adapter.judgments[:] = [_accept()]
    follow = _collect(session, "Check order_submit.py directly")
    assert isinstance(follow[-1], TurnFinished)
    assert len(session.conversation_history) > retained


# ---- 4: Wait for required background result (no premature delivery, no stall) ---------


def test_wait_background_at_batch_and_answer_prevents_premature_delivery_or_stall(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    adapter = AssessingAdapter(
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "order_routes.py"})),
            # While background task is still running, model issues an idle read -> wait_background
            _tool_request(ToolCall("2", "Read", {"file_path": "payment.py"})),
            # After background result arrives, model delivers verified conclusion.
            _final("结合后台排查结果：根因在 order_submit.py 未做幂等校验；建议补充幂等键。"),
        ],
        judgments=[
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "missing_evidence": ["Await background log analysis subagent"],
                "next_action": "investigate",
                "recovery_action": "wait_background",
                "focus": "Wait for running background analysis before concluding.",
            }),
            _accept(),
        ],
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, *_a: adapter)
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(OPENAI_ENTRY, tools)
    bg = tools.background

    async def drive():
        events = []
        async for event in session.run_turn(ORDER_GOAL, "k"):
            events.append(event)
            if isinstance(event, ToolCallFinished) and event.call_id == "1":
                bg.start_subagent("run-bg-1")
            if isinstance(event, ToolCallFinished) and event.call_id == "2":
                asyncio.get_running_loop().call_later(
                    0.03,
                    lambda: bg.finish_subagent(
                        "run-bg-1", "explore", "completed",
                        {"ok": True, "data": {"reply": "Found duplicate inserts in order_submit.py"}},
                        deliver=True,
                    ),
                )
        return events

    events = asyncio.run(asyncio.wait_for(drive(), 3))
    assert isinstance(events[-1], TurnFinished)
    assert sum(isinstance(e, BackgroundNotificationDelivered) for e in events) == 1
    assert adapter.judge_requests[0]["has_running_background"] is True
    assert len(adapter.requests) == 3


def test_wait_background_blocks_premature_answer_until_background_arrives(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    adapter = AssessingAdapter(
        script=[
            _tool_request(ToolCall("1", "Bash", {"command": "sleep 1", "background": True})),
            # Model tries to answer before the running background command completes.
            _final("猜测结论（后台未返回）。"),
            # After background completes and delivers, model gives real conclusion.
            _final("根据后台命令实际输出：order_submit.py 缺少幂等键。"),
        ],
        judgments=[
            # Candidate answer #1 arrives while background is running -> wait_background!
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": False,
                "missing_evidence": ["Wait for running background command output"],
                "next_action": "investigate",
                "recovery_action": "wait_background",
            }),
            _accept(),
        ],
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, *_a: adapter)
    tools = WorkspaceTools(tmp_path)
    original_exec = tools.execute

    def fake_exec(name, params):
        if name == "Bash":
            tools.background.start_subagent("bg-cmd-1")
            return {"ok": True, "data": {"backgrounded": True, "command_id": "bg-cmd-1"}}
        return original_exec(name, params)

    monkeypatch.setattr(tools, "execute", fake_exec)
    session = AgentSession(OPENAI_ENTRY, tools)

    async def drive():
        events = []
        scheduled = False
        async for event in session.run_turn(ORDER_GOAL, "k"):
            events.append(event)
            if not scheduled and isinstance(event, ToolCallFinished) and event.call_id == "1":
                scheduled = True
                asyncio.get_running_loop().call_later(
                    0.05,
                    lambda: tools.background.finish_subagent(
                        "bg-cmd-1", "explore", "completed",
                        {"ok": True, "data": {"reply": "Verified order_submit.py missing lock"}},
                        deliver=True,
                    ),
                )
        return events

    events = asyncio.run(asyncio.wait_for(drive(), 3))
    assert isinstance(events[-1], TurnFinished)
    assert "根据后台命令实际输出" in events[-1].reply
    assert sum(isinstance(e, BackgroundNotificationDelivered) for e in events) == 1
    assert len(adapter.requests) == 3


# ---- 5: Plateaued high cost + brand new unrelated files still converges ---------------


def test_plateau_high_cost_brand_new_unrelated_files_converges_and_stops(
    tmp_path: Path, monkeypatch
) -> None:
    script = []
    for i in range(40):
        (tmp_path / f"unrelated_{i}.py").write_text(f"UNRELATED = {i}\n", encoding="utf-8")
        # High plateaued cost (6000 every batch, NEVER rising >= 50%).
        usage = TokenUsage(output_tokens=6020, reasoning_tokens=6000, provider_reported=True)
        script.append([
            *_tool_request(ToolCall(str(i), "Read", {"file_path": f"unrelated_{i}.py"})),
            StreamDone(usage),
        ])
    unrelated = _judge_reply({
        "step_relation": "unrelated",
        "evidence_sufficient": False,
        "answer_complete": None,
        "missing_evidence": ["Inspect order_submit.py"],
        "next_action": "investigate",
        "recovery_action": "narrow",
        "strategy_changed": False,
        "focus": "Stop reading unrelated files; read order_submit.py.",
    })
    session, adapter = _make_assessing_session(tmp_path, monkeypatch, script, [unrelated] * 40)
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.blocked is not None
    assert any("order_submit.py" in q for q in stopped.blocked.open_questions)
    # Bounded termination well before exhausting all 40 brand-new files!
    assert len(adapter.requests) <= 6


# ---- 6: Effective high-cost long review completes; rising cost w/o conclusion stops ---


def test_effective_high_cost_long_review_finishes_without_premature_convergence(
    tmp_path: Path, monkeypatch
) -> None:
    script = []
    for i in range(24):
        (tmp_path / f"audit_{i}.py").write_text(f"# audited module {i}\n", encoding="utf-8")
        usage = TokenUsage(output_tokens=6020, reasoning_tokens=6000, provider_reported=True)
        script.append([
            *_tool_request(ToolCall(str(i), "Read", {"file_path": f"audit_{i}.py"})),
            StreamDone(usage),
        ])
    script.append(_final("已完成 24 个模块的完整只读审查，确认全部证据与修复建议。"))

    def judge(data: dict[str, Any]) -> list[Any]:
        if data["mode"] == "answer":
            return _accept()
        b = data["latest_step"]["batch"]
        return _judge_reply({
            "step_relation": "advancing",
            "evidence_sufficient": False,
            "answer_complete": None,
            "new_findings": [f"Audited module {b} [msg:{b * 2}]"],
            "missing_evidence": [f"Audit remaining module {b + 1}"],
            "next_action": "investigate",
            "recovery_action": "continue",
            "focus": f"Continue auditing audit_{b}.py.",
        })

    session, adapter = _make_assessing_session(tmp_path, monkeypatch, script, [judge] * 30)
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert len(adapter.requests) == 25
    assert session.goal_track.recovery_attempts == 0


def test_rising_cost_without_conclusion_stops_after_recovery_exhausted(
    tmp_path: Path, monkeypatch
) -> None:
    script = []
    for i in range(30):
        (tmp_path / f"wander_{i}.py").write_text(f"WANDER = {i}\n", encoding="utf-8")
        cost = 200 if i < 7 else 1200 + (i - 7) * 400
        usage = TokenUsage(output_tokens=cost + 20, reasoning_tokens=cost, provider_reported=True)
        script.append([
            *_tool_request(ToolCall(str(i), "Read", {"file_path": f"wander_{i}.py"})),
            StreamDone(usage),
        ])
    no_conclusion = _judge_reply({
        "step_relation": "no_new_info",
        "evidence_sufficient": False,
        "answer_complete": None,
        "missing_evidence": ["No verifiable root cause found yet"],
        "next_action": "investigate",
        "recovery_action": "narrow",
        "strategy_changed": False,
        "focus": "Verify root cause directly.",
    })
    session, adapter = _make_assessing_session(tmp_path, monkeypatch, script, [no_conclusion] * 30)
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.blocked is not None
    assert not session.progress_snapshot.can_finish
    assert len(adapter.requests) < 30


# ---- 7: Mid-turn user steer overrides autonomous delivery -----------------------------


def test_user_steer_overrides_autonomous_delivery(tmp_path: Path, monkeypatch) -> None:
    _seed_order_repo(tmp_path)
    adapter = AssessingAdapter(
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "order_submit.py"})),
            _tool_request(ToolCall("2", "Read", {"file_path": "payment.py"})),
            _tool_request(ToolCall("3", "Read", {"file_path": "inventory.py"})),
            # User steer interrupts forced delivery -> full tools kept, model reads shipping.py!
            _tool_request(ToolCall("4", "Read", {"file_path": "shipping.py"})),
            _final("按新指示已检查 shipping.py 并给出结果。"),
        ],
        judgments=[
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": True,
                "answer_complete": None,
                "missing_evidence": [],
                "next_action": "deliver",
                "recovery_action": "deliver",
            }),
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": True,
                "answer_complete": None,
                "missing_evidence": [],
                "next_action": "deliver",
                "recovery_action": "deliver",
            }),
            _accept(),
        ],
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, *_a: adapter)
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))

    async def drive():
        events = []
        async for event in session.run_turn(ORDER_GOAL, "k"):
            events.append(event)
            if isinstance(event, ToolCallFinished) and event.call_id == "3":
                # Enqueue steer right as batch 3 completes (which would otherwise force_deliver!)
                session.inbox.enqueue("先别总结，改为检查 shipping.py 的配置", "steer")
        return events

    events = asyncio.run(drive())
    assert isinstance(events[-1], TurnFinished)
    assert any(isinstance(e, SteerInjected) for e in events)
    # Request 4 (after steer) MUST have tools restored and contain the user's new instruction!
    assert adapter.requests[3]["tools"] != []
    assert "shipping.py" in adapter.requests[3]["history"][-1]["content"]


# ---- 8: Interactive Goal pauses on blocked/exhausted stop and resumes cleanly ---------


def test_goal_interactive_pause_on_blocked_skips_verify_and_resumes(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    worker, _ = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            # Round 1: recovery concludes blocked -> turn_stalled, NO verification runs.
            _tool_request(ToolCall("1", "Read", {"file_path": "payment.py"})),
            # After /goal resume: worker inspects real files and delivers.
            _tool_request(ToolCall("2", "Read", {"file_path": "order_submit.py"})),
            _final("根因在 order_submit.py 缺少幂等检查；建议接入 order_lock.py。"),
        ],
        judgments=[
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": ["payment.py is unrelated"],
                "missing_evidence": ["Check order_submit.py"],
                "next_action": "investigate",
                "recovery_action": "blocked",
                "blocking_reason": "Cannot verify without checking order_submit.py.",
            }),
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": ["order_submit.py skips idempotency"],
                "missing_evidence": [],
                "next_action": "deliver",
                "recovery_action": "deliver",
            }),
            _accept(),
        ],
    )
    reviewer_called = 0

    def reviewer_factory() -> tuple[AgentSession, str]:
        nonlocal reviewer_called
        reviewer_called += 1
        rev_adapter = FakeAdapter([
            _final('{"verdict": "achieved", "summary": "verified", "gaps": [], "evidence": ["order_submit.py"]}')
        ])
        monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, *_a: rev_adapter)
        return AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path), assess_goal=False), "rev"

    machine = GoalStateMachine(
        objective=ORDER_GOAL,
        criteria=GoalCriteria(checks=("touch checked.flag",), reviewer=True),
        budget=GoalBudget(max_rounds=3, max_stalls=2),
    )
    machine.start()
    runner1 = GoalRunner(
        machine=machine,
        worker_session=worker,
        worker_api_key="k",
        workspace_root=tmp_path,
        reviewer_factory=reviewer_factory,
    )

    async def run(r: GoalRunner, mode: str) -> None:
        async for _ in r.run(mode):
            pass

    asyncio.run(run(runner1, "round"))
    assert machine.status == "paused"
    assert machine.stop_reason == STOP_TURN_FAILED
    assert machine.completed_rounds == 0
    assert not (tmp_path / "checked.flag").exists()
    assert reviewer_called == 0
    assert runner1.last_error is not None and runner1.last_error.code == "turn_stalled"
    assert runner1.last_error.details["blocked"]["open_questions"]

    # Interactive resume runs the worker again; once it delivers, checks & reviewer run!
    resume_mode = machine.resume()
    assert resume_mode == "round"
    runner2 = GoalRunner(
        machine=machine,
        worker_session=worker,
        worker_api_key="k",
        workspace_root=tmp_path,
        reviewer_factory=reviewer_factory,
    )
    asyncio.run(run(runner2, resume_mode))
    assert machine.status == "achieved"
    assert (tmp_path / "checked.flag").exists()
    assert reviewer_called == 1
