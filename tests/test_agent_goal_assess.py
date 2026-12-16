"""Goal-relative progress, delivery readiness and stall-behavior tests.

Drives the canonical scenario ("查清重复提交订单的根因，给出可核查的代码证据和修复建议，
并且不修改代码") and its opposites across ordinary sessions and Goal runs:
1. Continuous unrelated new reads do not count as advancing toward the goal;
   when evidence is sufficient the loop transitions to delivery, and when
   evidence is missing it narrows onto open questions (or stops off-goal drift).
2. No new tool results while existing evidence is sufficient transitions to
   delivery instead of stalling.
3. A plausible candidate answer missing key evidence does not count as finished
   and pushes the loop back to verify the missing evidence.
4. Many tool calls eliminating necessary hypotheses count as advancing in both
   ordinary sessions (never falsely stopped) and Goal rounds (not stalled),
   while repeating a failure fingerprint without new goal insight still stalls.
5. Goal judges delivery readiness or missing evidence both mid-round (before
   the worker answers) and when the worker stops due to stall.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from snow_agent.core import agent_loop
from snow_agent.core.agent_events import TurnFailed, TurnFinished
from snow_agent.core.agent_goal import (
    GoalBudget,
    GoalCriteria,
    GoalStateMachine,
    GoalWorkerEvent,
)
from snow_agent.core.agent_goal_assess import (
    GoalTrack,
    looks_like_evidence_goal,
    parse_goal_assessment,
)
from snow_agent.core.agent_goal_verify import GoalRunner
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextPart,
    TokenUsage,
    ToolCall,
)
from test_agent_loop import (
    OPENAI_ENTRY,
    FakeAdapter,
    _collect,
    _final,
    _tool_request,
)

ORDER_GOAL = "查清重复提交订单的根因，给出可核查的代码证据和修复建议，并且不修改代码"


def _judge_reply(payload: dict[str, Any]) -> list[Any]:
    text = json.dumps(payload, ensure_ascii=False)
    return [
        AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
        StreamDone(TokenUsage(input_tokens=80, output_tokens=30, total_tokens=110, provider_reported=True)),
    ]


class AssessingAdapter(FakeAdapter):
    """FakeAdapter that also handles ``assess_goal`` with scripted JSON judgments."""

    def __init__(self, script: list[Any], judgments: list[Any]) -> None:
        super().__init__(script)
        self.judgments = list(judgments)
        self.judge_requests: list[dict[str, Any]] = []

    async def assess_goal(
        self,
        history: list[Any],
        api_key: str,
        *,
        thinking: Any = None,
    ) -> Any:
        data = json.loads(history[-1]["content"])
        self.judge_requests.append(data)
        item = self.judgments.pop(0) if self.judgments else []
        if callable(item):
            item = item(data)
        for event in item:
            yield event


def _seed_order_repo(root: Path) -> None:
    (root / "order_routes.py").write_text(
        "def post_order(req):\n    return create_order(req.user_id, req.payload)\n",
        encoding="utf-8",
    )
    (root / "order_submit.py").write_text(
        "def create_order(user_id, payload):\n"
        "    # BUG: client retries on 504 without an idempotency key check\n"
        "    return db.insert_order(user_id, payload)\n",
        encoding="utf-8",
    )
    (root / "order_lock.py").write_text(
        "def check_idempotency(key):\n"
        "    # Unused helper: never wired into create_order\n"
        "    return False\n",
        encoding="utf-8",
    )
    for mod in ("payment.py", "inventory.py", "notification.py", "shipping.py", "billing.py"):
        (root / mod).write_text(f"# Unrelated {mod} module\nVALUE = {mod!r}\n", encoding="utf-8")


def _make_assessing_session(
    tmp_path: Path,
    monkeypatch,
    script: list[Any],
    judgments: list[Any],
) -> tuple[AgentSession, AssessingAdapter]:
    adapter = AssessingAdapter(script, judgments)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    return session, adapter


def _assistant_steps(session: AgentSession) -> list[Any]:
    return [m.progress for m in session.conversation_history if m.role == "assistant"]


# ---- Requirement 1: unrelated new reads -----------------------------------------------


def test_unrelated_reads_do_not_advance_and_transition_to_delivery_when_ready(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(
                ToolCall("1", "Read", {"file_path": "order_submit.py"}),
                ToolCall("2", "Read", {"file_path": "order_lock.py"}),
            ),
            # Model wanders into unrelated modules despite already having the root cause.
            _tool_request(ToolCall("3", "Read", {"file_path": "payment.py"})),
            _tool_request(ToolCall("4", "Read", {"file_path": "inventory.py"})),
            _final(
                "根因：order_submit.py:1-3 的 create_order 未校验幂等键，order_lock.py 的"
                " check_idempotency 未接入。修复建议：在 create_order 入口强制校验幂等键并加唯一约束。"
            ),
        ],
        judgments=[
            # Batch 2 (payment.py): unrelated, and evidence is already sufficient -> nudge delivery
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": ["order_submit.py:create_order skips idempotency [msg:2][msg:3]"],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "deliver",
                "focus": "Organize code evidence and fix recommendations and deliver now.",
            }),
            # Batch 3 (inventory.py): still unrelated and already nudged -> force tools=()
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "deliver",
                "focus": "Deliver the final root-cause analysis now.",
            }),
            # Candidate answer verified -> accepted
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
        ],
    )

    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].files == ()  # constraint: do not modify code
    b1, b2, b3, final = _assistant_steps(session)
    assert b1.advanced and b1.last_advance == 3
    # Reading payment.py and inventory.py does NOT count as advancing toward the goal.
    assert not b2.advanced and b2.goal_relation == "unrelated"
    assert b2.off_goal_evidence == b2.new_evidence and b2.last_advance == 3
    assert b2.acceptance == "ready"
    assert not b3.advanced and b3.goal_relation == "unrelated"
    assert b3.last_advance == 3 and b3.acceptance == "ready"
    # Delivery guidance entered request 3, and request 4 forced delivery with tools=().
    assert "[Snow Goal Assessment]" in adapter.requests[2]["history"][-1]["content"]
    assert adapter.requests[3]["tools"] == []
    assert final.acceptance == "satisfied" and final.can_finish


def test_unrelated_reads_when_evidence_missing_narrow_scope_or_stop_off_goal(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    unrelated_judgment = _judge_reply({
        "step_relation": "unrelated",
        "evidence_sufficient": False,
        "answer_complete": None,
        "new_findings": [],
        "new_eliminated_hypotheses": [],
        "missing_evidence": ["Inspect order_submit.py and idempotency check in order module"],
        "next_action": "investigate",
        "focus": "Stop reading payment/inventory/notification; inspect order_submit.py.",
    })
    # Persistent unrelated reads never reset stall and stop with off_goal_exploration.
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(ToolCall("1", "Read", {"file_path": "payment.py"})),
            _tool_request(ToolCall("2", "Read", {"file_path": "inventory.py"})),
            _tool_request(ToolCall("3", "Read", {"file_path": "notification.py"})),
            _tool_request(ToolCall("4", "Read", {"file_path": "shipping.py"})),
            _tool_request(ToolCall("5", "Read", {"file_path": "billing.py"})),
        ],
        judgments=[unrelated_judgment] * 5,
    )
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.stall_reason == "off_goal_exploration"
    assert len(adapter.requests) == 5
    # Focus-narrowing directive naming the missing evidence was injected after batch 2.
    assert "order_submit.py" in adapter.requests[2]["history"][-1]["content"]
    assert all(not step.advanced for step in _assistant_steps(session)[1:])
    assert session.progress_snapshot.acceptance == "insufficient"


# ---- Requirement 2: no new tool results when evidence is already sufficient -----------


def test_no_new_tool_results_transitions_to_delivery_when_evidence_sufficient(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    ready_no_new = _judge_reply({
        "step_relation": "no_new_info",
        "evidence_sufficient": True,
        "answer_complete": None,
        "new_findings": ["order_submit.py lacks idempotency check [msg:2]"],
        "new_eliminated_hypotheses": [],
        "missing_evidence": [],
        "next_action": "deliver",
        "focus": "Enough evidence collected; deliver the root cause and fix recommendations.",
    })
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            _tool_request(
                ToolCall("1", "Read", {"file_path": "order_submit.py"}),
                ToolCall("2", "Read", {"file_path": "order_lock.py"}),
            ),
            # Empty search produces zero new tool evidence.
            _tool_request(ToolCall("3", "Grep", {"pattern": "nonexistent_token"})),
            # Model repeats empty search instead of answering -> forced delivery with tools=().
            _tool_request(ToolCall("4", "Grep", {"pattern": "still_nonexistent"})),
            _final("根因在 order_submit.py:create_order 未接入 order_lock.py 幂等检查；建议接入并加唯一索引。"),
        ],
        judgments=[
            ready_no_new,
            ready_no_new,
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert adapter.requests[3]["tools"] == []
    assert session.progress_snapshot.acceptance == "satisfied"
    assert session.progress_snapshot.can_finish


# ---- Requirement 3: plausible answer lacking key evidence cannot finish ---------------


def test_premature_answer_lacking_key_evidence_is_rejected_until_verified(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    assert looks_like_evidence_goal(ORDER_GOAL)
    session, adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            # 0-tool premature answer that sounds plausible but has no code evidence.
            _final("根因是前端提交按钮缺少防抖，建议在前端加防抖锁。"),
            # After pushback, model inspects actual code.
            _tool_request(
                ToolCall("1", "Read", {"file_path": "order_submit.py"}),
                ToolCall("2", "Read", {"file_path": "order_lock.py"}),
            ),
            _final("根因是 order_submit.py:create_order 未调用 order_lock.py:check_idempotency；建议接入幂等键校验。"),
        ],
        judgments=[
            # Candidate answer #1 rejected as missing key evidence
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": False,
                "answer_complete": False,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": ["Verify backend order submission code and idempotency logic"],
                "next_action": "investigate",
                "focus": "Read the backend order submission handler before concluding.",
            }),
            # Candidate answer #2 verified against read files -> accepted
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": ["Verified root cause in order_submit.py [msg:5]"],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
        ],
    )
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert "order_submit.py" in events[-1].reply
    first_answer, read_batch, final_answer = _assistant_steps(session)
    # The plausible-looking unsupported answer was NOT allowed to finish.
    assert first_answer.acceptance == "insufficient"
    assert "evidence" in first_answer.remaining and not first_answer.can_finish
    assert final_answer.acceptance == "satisfied" and final_answer.can_finish
    # Pushback message gave the model the missing evidence before request 2.
    assert "Verify backend order submission code" in adapter.requests[1]["history"][-1]["content"]


def test_repeated_unsupported_answers_stop_with_insufficient_evidence_instead_of_finishing(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    reject = _judge_reply({
        "step_relation": "no_new_info",
        "evidence_sufficient": False,
        "answer_complete": False,
        "new_findings": [],
        "new_eliminated_hypotheses": [],
        "missing_evidence": ["No verifiable code evidence from order_submit.py"],
        "next_action": "investigate",
        "focus": "Read order_submit.py.",
    })
    session, _ = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[_final("猜测是前端问题")] * 4,
        judgments=[reject] * 4,
    )
    events = _collect(session, ORDER_GOAL)
    stopped = events[-1]
    assert isinstance(stopped, TurnFailed) and stopped.code == "turn_stalled"
    assert stopped.stall_reason == "insufficient_evidence"
    assert not session.progress_snapshot.can_finish
    assert session.progress_snapshot.acceptance == "insufficient"


# ---- Requirement 4: many hypothesis-eliminating calls keep advancing ------------------


def test_many_hypothesis_eliminations_continue_without_false_cost_stall(
    tmp_path: Path, monkeypatch
) -> None:
    script = []
    for i in range(24):
        (tmp_path / f"hyp_{i}.py").write_text(f"# hypothesis {i}: ruled out\n", encoding="utf-8")
        cost = 200 if i < 7 else 1100 + (i - 7) * 350
        usage = TokenUsage(output_tokens=cost + 20, reasoning_tokens=cost, provider_reported=True)
        script.append([
            *_tool_request(ToolCall(str(i), "Read", {"file_path": f"hyp_{i}.py"})),
            StreamDone(usage),
        ])
    script.append(_final("已逐一排除 24 个假设，定位到最终根因并给出修复建议。"))

    def judge(data: dict[str, Any]) -> list[Any]:
        if data["mode"] == "answer":
            return _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            })
        b = data["latest_step"]["batch"]
        return _judge_reply({
            "step_relation": "hypothesis_eliminated",
            "evidence_sufficient": False,
            "answer_complete": None,
            "new_findings": [],
            "new_eliminated_hypotheses": [f"Eliminated hypothesis #{b}"],
            "missing_evidence": [f"Check remaining hypothesis #{b + 1}"],
            "next_action": "investigate",
            "focus": f"Check hypothesis #{b + 1}.",
        })

    session, _ = _make_assessing_session(tmp_path, monkeypatch, script, [judge] * 30)
    events = _collect(session, ORDER_GOAL)
    assert isinstance(events[-1], TurnFinished)
    assert session.progress_snapshot.goal_insights >= 23
    assert session.progress_snapshot.can_finish


# ---- Requirement 5: Goal mid-round judgment & pure-analysis non-stall -----------------


def test_goal_mid_round_judgment_and_pure_analysis_round_not_stalled(
    tmp_path: Path, monkeypatch
) -> None:
    _seed_order_repo(tmp_path)
    mid_round_seen: list[tuple[str, tuple[str, ...]]] = []

    worker, worker_adapter = _make_assessing_session(
        tmp_path,
        monkeypatch,
        script=[
            # Round 1: pure analysis eliminating hypotheses (no files changed!)
            _tool_request(ToolCall("1", "Read", {"file_path": "order_routes.py"})),
            _tool_request(ToolCall("2", "Read", {"file_path": "payment.py"})),
            _final("Round 1: 排除了路由入口和支付模块，尚需检查 order_submit.py。"),
            # Round 2: same review gap & no new insight -> counts as stalled!
            _tool_request(ToolCall("3", "Read", {"file_path": "inventory.py"})),
            _final("Round 2: 无新发现。"),
            # Round 3: finds actual root cause and delivers
            _tool_request(
                ToolCall("4", "Read", {"file_path": "order_submit.py"}),
                ToolCall("5", "Read", {"file_path": "order_lock.py"}),
            ),
            _final("根因在 order_submit.py:create_order 未接入 order_lock.py 幂等检查，建议接入并加唯一索引。"),
        ],
        judgments=[
            # Round 1 batch 1: hypothesis eliminated (mid-round judgment before worker finishes!)
            _judge_reply({
                "step_relation": "hypothesis_eliminated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": [],
                "new_eliminated_hypotheses": ["Ruled out order_routes.py [msg:2]"],
                "missing_evidence": ["Check order_submit.py for duplicate submission root cause"],
                "next_action": "investigate",
                "focus": "Inspect order_submit.py next.",
            }),
            # Round 1 batch 2: unrelated read, evidence still missing
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": ["Check order_submit.py for duplicate submission root cause"],
                "next_action": "investigate",
                "focus": "Inspect order_submit.py.",
            }),
            # Round 1 answer: allow round 1 handoff to reviewer
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
            # Round 2 batch 1: unrelated, zero new insights
            _judge_reply({
                "step_relation": "unrelated",
                "evidence_sufficient": False,
                "answer_complete": None,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": ["Check order_submit.py for duplicate submission root cause"],
                "next_action": "investigate",
                "focus": "Inspect order_submit.py.",
            }),
            # Round 2 answer: hand off to reviewer
            _judge_reply({
                "step_relation": "no_new_info",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
            # Round 3 batch 1: root cause verified -> ready to deliver
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": None,
                "new_findings": ["create_order skips check_idempotency [msg:14][msg:15]"],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "deliver",
                "focus": "Deliver root cause and fix recommendations.",
            }),
            # Round 3 answer: accepted
            _judge_reply({
                "step_relation": "advancing",
                "evidence_sufficient": True,
                "answer_complete": True,
                "new_findings": [],
                "new_eliminated_hypotheses": [],
                "missing_evidence": [],
                "next_action": "accept",
                "focus": "",
            }),
        ],
    )

    reviewer_verdicts = iter([
        '{"verdict": "continue", "summary": "root cause still missing",'
        ' "gaps": ["verify order_submit.py idempotency"], "evidence": ["order_routes.py"]}',
        '{"verdict": "continue", "summary": "root cause still missing",'
        ' "gaps": ["verify order_submit.py idempotency"], "evidence": ["order_routes.py"]}',
        '{"verdict": "achieved", "summary": "root cause and recommendations verified",'
        ' "gaps": [], "evidence": ["order_submit.py", "order_lock.py"]}',
    ])

    def reviewer_factory() -> tuple[AgentSession, str]:
        rev_adapter = FakeAdapter([_final(next(reviewer_verdicts))])
        monkeypatch.setattr(agent_loop, "build_adapter", lambda _e, *_a: rev_adapter)
        return AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path), assess_goal=False), "rev-key"

    machine = GoalStateMachine(
        objective=ORDER_GOAL,
        criteria=GoalCriteria(reviewer=True),
        budget=GoalBudget(max_rounds=4, max_stalls=2),
    )
    machine.start()
    runner = GoalRunner(
        machine=machine,
        worker_session=worker,
        worker_api_key="worker-key",
        workspace_root=tmp_path,
        reviewer_factory=reviewer_factory,
    )

    async def drive() -> None:
        async for event in runner.run("round"):
            if isinstance(event, GoalWorkerEvent) and worker.goal_assessment is not None:
                mid_round_seen.append(
                    (worker.goal_assessment.acceptance, worker.goal_assessment.missing_evidence)
                )

    asyncio.run(drive())
    # Mid-round judgment happened while Worker was still investigating (before answering).
    assert any(
        acc == "insufficient" and any("order_submit.py" in g for g in gaps)
        for acc, gaps in mid_round_seen
    )
    assert any(acc == "ready" for acc, _ in mid_round_seen)
    assert machine.status == "achieved"
    r1, r2, r3 = machine.rounds
    # Round 1: pure analysis eliminating a necessary hypothesis -> NOT stalled!
    assert r1.files == () and r1.goal_progress is True and r1.stalled is False
    # Round 2: identical failure fingerprint AND no new goal insight -> stalled!
    assert r2.files == () and r2.goal_progress is False and r2.stalled is True
    # Round 3: achieved with zero file edits.
    assert r3.files == () and r3.review is not None and r3.review.verdict == "achieved"
    assert len(worker_adapter.judge_requests) >= 5


# ---- Fail-closed parser & redaction hygiene -------------------------------------------


def test_parse_goal_assessment_fail_closed_and_redaction() -> None:
    # Answer marked complete with listed missing evidence downgrades to insufficient.
    bad = parse_goal_assessment(
        json.dumps({
            "step_relation": "advancing",
            "evidence_sufficient": True,
            "answer_complete": True,
            "missing_evidence": ["check order_lock.py"],
            "next_action": "accept",
        }),
        mode="answer",
    )
    assert bad is not None and bad.acceptance == "insufficient" and not bad.evidence_sufficient

    # Batch marked sufficient with empty missing_evidence -> ready to deliver.
    good = parse_goal_assessment(
        '```json\n{"step_relation": "unrelated", "evidence_sufficient": true,'
        ' "answer_complete": null, "missing_evidence": [], "next_action": "deliver"}\n```',
        mode="batch",
    )
    assert good is not None and good.acceptance == "ready" and good.next_action == "deliver"
    assert parse_goal_assessment("not json at all", mode="batch") is None

    track = GoalTrack()
    assert "off_goal_exploration" in track.stalled_preview("off_goal_exploration")
