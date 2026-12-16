"""Task-level baseline records, labels, comparison and failure usage."""

from __future__ import annotations

import asyncio
import json
from dataclasses import fields
from pathlib import Path

import pytest

from snow_agent.core.agent_events import TurnFailed
from snow_agent.core.agent_task_ledger import (
    TaskTiming,
    assemble_ledger,
    ledger_sums_to_wall,
)
from snow_agent.core.agent_usage import (
    ContextUsageSnapshot,
    TokenUsage,
    attach_requested_usage,
    requested_usage,
)
from snow_agent.core.capabilities import find_command
from snow_agent.core.eval_baseline import (
    apply_score,
    build_run,
    compare_records,
    hash_tree,
    label_run,
    load_task_set,
)
from snow_agent.core.model_messages import RequestMetrics
from snow_agent.core.services.eval_baseline import _init_repo, run_checklist
from snow_agent.core.services.agent_run import _consume_one_turn
from snow_agent.core.errors import SnowError

ROOT = Path(__file__).resolve().parents[1] / "eval" / "tasks"
PASSING_SCORE = {
    "root_cause_correct": True,
    "evidence_complete": True,
    "needs_nudge": False,
    "saw_root_cause": True,
}


def _usage(total: int) -> dict:
    return {"total_tokens": total, "requests": 1, "summary": {"requests": 0, "total_tokens": 0}}


def _run(
    *,
    task_id: str = "single-defect",
    wall_ms: int = 100,
    tokens: int | None = 10,
    exit_code: int = 0,
    timed_out: bool = False,
    check: bool = True,
    code: str | None = None,
    score: dict | None = None,
    batches: int = 2,
) -> dict:
    envelope = {"ok": exit_code == 0, "reply": "done", "session_id": "s-1"}
    if tokens is not None:
        envelope["usage"] = _usage(tokens)
    if code:
        envelope = {"ok": False, "error": {"code": code, "details": {}}}
        if tokens is not None:
            envelope["error"]["details"]["usage"] = _usage(tokens)
    run = build_run(
        task_id=task_id,
        kind="finish-soon",
        repeat=1,
        snapshot_hash="abc",
        session_id="s-1",
        exit_code=exit_code,
        timed_out=timed_out,
        wall_ms=wall_ms,
        envelope=envelope,
        session_export={"messages": [{
            "role": "assistant",
            "request_metrics": {
                "model_ms": 10,
                "tool_batch_ms": 20,
                "tool_call_count": batches,
                "tool_error_count": 0,
                "estimated_input_tokens": 40,
            },
        }]},
        session_export_error=None,
        answer_file=None,
        check={"passed": check, "exit_code": 0 if check else 1, "stdout": "", "stderr": ""},
    )
    if timed_out:
        envelope_timing = {"recovery_wait_ms": 0, "compaction_ms": 0, "background_wait_ms": 0}
        run["envelope"] = {"task_timing": envelope_timing}
        run = build_run(
            task_id=task_id, kind="finish-soon", repeat=1, snapshot_hash="abc",
            session_id=None, exit_code=None, timed_out=True, wall_ms=wall_ms,
            envelope={"task_timing": envelope_timing}, session_export=None,
            session_export_error=None, answer_file=None,
            check={"passed": False, "exit_code": None, "stdout": "", "stderr": ""},
        )
    run["score"] = score
    run["label"] = label_run(run)
    return run


def _record(name: str, runs: list[dict], **manifest_overrides) -> dict:
    manifest = {
        "task_set_hash": "set",
        "model_id": "gpt-6-luna",
        "thinking": "medium",
        "repeats": 1,
        "timeout_seconds": 2700,
        "tool_mode": "agent_run_auto",
    }
    manifest.update(manifest_overrides)
    return {"name": name, "manifest": manifest, "runs": runs}


def test_ledger_sums_to_wall_and_goal_time_is_unmeasured() -> None:
    ledger = assemble_ledger(
        100, model_ms=10, tool_batch_ms=20, recovery_wait_ms=5, compaction_ms=7,
        background_wait_ms=8,
    )
    assert ledger_sums_to_wall(ledger)
    assert ledger["residual_ms"] == 50
    assert ledger["goal_review"] == "unmeasured"
    assert ledger["goal_check"] == "unmeasured"
    assert 0 not in (ledger["goal_review"], ledger["goal_check"])
    incomplete = assemble_ledger(
        100, model_ms=None, tool_batch_ms=0, recovery_wait_ms=0, compaction_ms=0,
        background_wait_ms=0,
    )
    assert incomplete["residual_ms"] is None
    assert not ledger_sums_to_wall(incomplete)


def test_labels_for_timeout_false_stop_and_wrong_answer() -> None:
    stalled = _run(exit_code=1, check=False, code="turn_stalled", score=PASSING_SCORE)
    assert label_run(stalled) == "false_stop"
    wrong = _run(exit_code=0, check=False, score={**PASSING_SCORE, "root_cause_correct": False})
    assert label_run(wrong) == "wrong"
    assert label_run(_run(timed_out=True)) == "timeout"
    assert label_run(_run(score=None)) == "pending"
    seen = _run(exit_code=1, check=True, code="turn_stalled", score={
        **PASSING_SCORE, "saw_root_cause": True,
    })
    assert label_run(seen) == "false_stop"


def test_fast_wrong_group_ranks_behind_slow_success_and_keeps_cost() -> None:
    fast = _record("fast", [_run(wall_ms=10, tokens=4, check=False, score={
        "root_cause_correct": False, "evidence_complete": False, "needs_nudge": True,
        "saw_root_cause": False,
    })])
    slow = _record("slow", [_run(wall_ms=900, tokens=80, check=True, score=PASSING_SCORE)])
    report = compare_records(fast, slow)
    assert report["verdict"]["worse"] == "fast"
    assert report["ranking"][0] == "slow"
    assert report["consumption"]["fast"]["wall_ms_sum"] == 10
    assert report["consumption"]["fast"]["known_tokens_sum"] == 4
    assert "tool_batches" not in report["verdict"]["reasons"]["fast"]


def test_missing_score_withholds_rates_but_keeps_consumption() -> None:
    left = _record("left", [_run(score=PASSING_SCORE, tokens=5, wall_ms=40)])
    right = _record("right", [_run(score=PASSING_SCORE, tokens=5, wall_ms=40)])
    assert compare_records(left, right)["verdict"]["worse"] is None
    right["runs"][0]["score"] = None
    right["runs"][0]["label"] = label_run(right["runs"][0])
    withheld = compare_records(left, right)
    assert withheld["rates"] is None
    assert withheld["verdict"] is None
    assert withheld["reason"] == "pending_scores"
    assert withheld["consumption"]["right"]["wall_ms_sum"] == 40
    assert withheld["consumption"]["right"]["known_tokens_sum"] == 5


def test_manifest_mismatch_stops_without_a_verdict() -> None:
    left = _record("left", [_run(score=PASSING_SCORE)])
    right = _record("right", [_run(score=PASSING_SCORE)], model_id="other")
    report = compare_records(left, right)
    assert report["compared"] is False
    assert report["verdict"] is None
    assert "model_id" in report["mismatches"]


def test_unknown_tokens_are_not_counted_as_zero() -> None:
    run = build_run(
        task_id="single-defect", kind=None, repeat=1, snapshot_hash="h", session_id=None,
        exit_code=1, timed_out=False, wall_ms=12, envelope={"ok": False, "error": {"code": "x"}},
        session_export=None, session_export_error="missing", answer_file=None,
        check={"passed": False, "exit_code": 1, "stdout": "", "stderr": ""},
    )
    assert run["usage"] is None and run["tokens_known"] is False
    record = _record("bare", [run])
    consumption = compare_records(record, record)["consumption"]["bare"]
    assert consumption["known_tokens_sum"] == 0
    assert consumption["unknown_token_runs"] == 1


def test_failure_usage_follows_any_request_not_only_summaries() -> None:
    empty = ContextUsageSnapshot(
        last_request=None, turn_usage=TokenUsage(), session_usage=TokenUsage(),
        turn_requests=0, session_requests=0, session_turns=0, context_tokens=None,
        context_window=None, context_ratio=None, context_source="unknown",
        summary_requests=0,
    )
    assert requested_usage(empty) is None
    assert requested_usage(None) is None
    charged = ContextUsageSnapshot(
        last_request=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        turn_usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        session_usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7, provider_reported=True),
        turn_requests=1, session_requests=1, session_turns=0, context_tokens=7,
        context_window=100, context_ratio=0.07, context_source="provider",
        summary_requests=0,
    )
    usage = requested_usage(charged)
    assert usage is not None and usage["requests"] == 1 and usage["summary"]["requests"] == 0
    details: dict = {}
    attach_requested_usage(details, charged)
    assert details["usage"]["total_tokens"] == 7

    class Session:
        usage_snapshot = charged

        async def run_turn(self, *_args, **_kwargs):
            yield TurnFailed("model_request_failed", "no", (), ())

    with pytest.raises(SnowError) as caught:
        asyncio.run(_consume_one_turn(Session(), "task", "key"))
    assert caught.value.details["usage"]["requests"] == 1
    assert caught.value.details["usage"]["summary"]["requests"] == 0


def test_request_metrics_field_set_is_unchanged() -> None:
    assert {item.name for item in fields(RequestMetrics)} == {
        "request_no", "model_ms", "tool_batch_ms", "tool_call_count", "tool_error_count",
        "estimated_input_tokens", "first_event_ms", "context_window", "input_tokens",
        "output_tokens", "reasoning_tokens", "cached_input_tokens",
        "cache_creation_input_tokens",
    }


def test_recovery_and_compaction_spans_pair_start_with_end(monkeypatch) -> None:
    now = {"value": 0}

    def clock() -> int:
        return now["value"]

    monkeypatch.setattr("snow_agent.core.agent_task_ledger.monotonic_ns", clock)
    from snow_agent.core.agent_events import CompactionProgress, ModelRecoveryWait
    from snow_agent.core.agent_recovery import Recovery

    timing = TaskTiming()
    now["value"] = 0
    timing.observe(ModelRecoveryWait(Recovery(kind="minute", retry_at=1)))
    now["value"] = 5_000_000
    timing.observe(ModelRecoveryWait(None))
    timing.observe(CompactionProgress("reduced", 10, 8))
    timing.observe(CompactionProgress("started", 8, 8))
    now["value"] = 8_000_000
    timing.observe(CompactionProgress("completed", 8, 4))
    assert timing.spans() == {
        "recovery_wait_ms": 5, "compaction_ms": 3, "background_wait_ms": 0,
    }


def test_task_set_has_four_reachable_checks(tmp_path: Path) -> None:
    loaded = load_task_set(ROOT)
    assert [task["id"] for task in loaded["tasks"]] == [
        "answer-in-file", "call-chain", "single-defect", "three-hypotheses",
    ]
    fixes = {
        "single-defect": ("src/quote.py", "def quote_tax_cents(amount_cents: int) -> int:\n    return amount_cents // 10\n",
                          "quote_tax_cents returned 0\n"),
        "answer-in-file": (None, None, "config/limits.yaml has request_timeout_ms: 17300\n"),
        "call-chain": ("pkg/leaf.py", "def apply_rate(cents: int) -> int:\n    return cents // 2\n",
                       "the leaf apply_rate doubled the amount\n"),
        "three-hypotheses": (
            "svc/gate.py",
            "def allow(user: str) -> bool:\n    return bool(user.strip())\n",
            "excluded: offset_seconds | offset is already 0\n"
            "excluded: flag_enabled | login passes yes\n"
            "cause: allow | only admin was accepted\n",
        ),
    }
    for task in loaded["tasks"]:
        workspace = tmp_path / task["id"]
        workspace.mkdir()
        for path in task["snapshot"].rglob("*"):
            if path.is_file():
                target = workspace / path.relative_to(task["snapshot"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        _init_repo(workspace)
        before = hash_tree(task["snapshot"])
        reply = tmp_path / f"{task['id']}.reply"
        reply.write_text("unfixed", encoding="utf-8")
        failed = _accept(task["accept"], workspace, reply)
        assert failed != 0
        rel, body, text = fixes[task["id"]]
        if rel:
            (workspace / rel).write_text(body, encoding="utf-8")
        reply.write_text(text, encoding="utf-8")
        assert _accept(task["accept"], workspace, reply) == 0
        assert hash_tree(task["snapshot"]) == before


def _accept(script: Path, workspace: Path, reply: Path) -> int:
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env["SNOW_EVAL_REPLY_FILE"] = str(reply)
    completed = subprocess.run(
        [sys.executable, str(script)], cwd=workspace, env=env, capture_output=True, text=True,
    )
    return completed.returncode


def test_checklist_records_one_pass_without_a_real_model(tmp_path: Path) -> None:
    before = {task["id"]: hash_tree(task["snapshot"]) for task in load_task_set(ROOT)["tasks"]}
    calls: list[list[str]] = []

    def execute(argv, *, cwd, stdin, timeout):
        calls.append(list(argv))
        if "sessions" in argv:
            return {
                "exit_code": 0, "timed_out": False, "wall_ms": 1, "stderr": "",
                "stdout": json.dumps({"messages": [{
                    "role": "assistant",
                    "parts": [
                        {"type": "tool_call", "name": "Read", "arguments": {"file_path": "config/limits.yaml"}},
                        {"type": "tool_call", "name": "Read", "arguments": {"file_path": "docs/guide.md"}},
                    ],
                    "request_metrics": {
                        "model_ms": 10, "tool_batch_ms": 20, "tool_call_count": 2,
                        "tool_error_count": 0, "estimated_input_tokens": 80,
                    },
                }]}),
            }
        return {
            "exit_code": 0, "timed_out": False, "wall_ms": 100, "stderr": "",
            "stdout": json.dumps({
                "ok": True, "session_id": "s-eval", "reply": "placeholder",
                "usage": _usage(9),
                "task_timing": {
                    "recovery_wait_ms": 1, "compaction_ms": 2, "background_wait_ms": 3,
                },
            }),
        }

    output = tmp_path / "record.json"
    record = run_checklist(
        model_id="gpt-6-luna", thinking="medium", tasks_root=ROOT, repeats=1,
        timeout_seconds=30, output=output, execute=execute, revision="rev-test",
        name="once",
    )
    assert record["snow_revision"] == "rev-test"
    assert record["manifest"] == {
        "task_set_hash": hash_tree(ROOT),
        "model_id": "gpt-6-luna",
        "thinking": "medium",
        "repeats": 1,
        "timeout_seconds": 30,
        "tool_mode": "agent_run_auto",
    }
    assert [run["task_id"] for run in record["runs"]] == [
        "answer-in-file", "call-chain", "single-defect", "three-hypotheses",
    ]
    for run in record["runs"]:
        assert run["snapshot_hash"]
        assert run["session_id"] == "s-eval"
        assert run["wall_ms"] == 100
        assert ledger_sums_to_wall(run["ledger"])
        assert run["tool_batches"] == 1
        assert run["tool_calls"] == 2
        assert run["ledger"]["goal_review"] == "unmeasured"
    answer = next(run for run in record["runs"] if run["task_id"] == "answer-in-file")
    assert answer["calls_after_answer_file"] == 1
    assert answer["check"]["passed"] is False
    agent_calls = [argv for argv in calls if "sessions" not in argv]
    assert agent_calls and all("--goal" not in argv and "--continue" not in argv and "--session" not in argv for argv in agent_calls)
    assert all(argv[argv.index("--model") + 1] == "gpt-6-luna" for argv in agent_calls)
    assert all(argv[argv.index("--reasoning") + 1] == "medium" for argv in agent_calls)
    assert before == {task["id"]: hash_tree(task["snapshot"]) for task in load_task_set(ROOT)["tasks"]}
    run_decl = find_command(("eval", "run"))
    assert run_decl.option("--repeats").default == "3"
    assert run_decl.option("--timeout").default == "45m"


def test_fewer_batches_is_not_an_improvement() -> None:
    fewer = _record("fewer", [_run(score=PASSING_SCORE, wall_ms=200, tokens=20, batches=1)])
    more = _record("more", [_run(score=PASSING_SCORE, wall_ms=100, tokens=20, batches=8)])
    report = compare_records(fewer, more)
    assert report["verdict"]["worse"] == "fewer"
    assert "median_wall_up" in report["verdict"]["reasons"]["fewer"]


def test_apply_score_refuses_a_missing_run() -> None:
    record = _record("x", [_run()])
    with pytest.raises(SnowError) as caught:
        apply_score(
            record, task_id="missing", repeat=1, root_cause_correct=True,
            evidence_complete=True, needs_nudge=False,
        )
    assert caught.value.code == "eval_run_not_found"
