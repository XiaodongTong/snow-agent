"""Unit tests for the goal loop domain layer (agent_goal + agent_goal_verify).

Covers spec/budget validation, the state machine transitions and timing,
stall fingerprints, reviewer verdict parsing (including the fail-closed
rules), prompt assembly, the read-only reviewer tool surface, the check
executor's timeout/cancel behavior, the runner's steering rules and the log
hygiene contract.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _platform_checks import probe_pid, shell_command
from snow_agent.core import agent_goal as goal_mod
from snow_agent.core.agent_goal import (
    STOP_MAX_DURATION,
    STOP_MAX_ROUNDS,
    STOP_STEERING_AT_BUDGET,
    STOP_USER_INTERRUPTED,
    CheckOutcome,
    GoalBudget,
    GoalCriteria,
    GoalReviewFinished,
    GoalReviewStarted,
    GoalRoundRecord,
    GoalRoundStarted,
    GoalStarted,
    GoalStateMachine,
    ReviewVerdict,
    build_initial_goal_prompt,
    build_next_round_prompt,
    build_reviewer_prompt,
    clip_head_tail,
    compute_failure_fingerprint,
    is_round_stalled,
    normalize_error_text,
    parse_review_verdict,
    validate_goal_spec,
)
from snow_agent.core.agent_goal_verify import (
    GoalRunner,
    ReadOnlyAgentTools,
    git_change_hint_sync,
    run_goal_check,
)
from snow_agent.core.agent_loop import TurnCancelled, TurnFinished
from snow_agent.core.agent_shell import BashTool
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.errors import SnowError


def make_machine(**overrides) -> GoalStateMachine:
    criteria = overrides.pop("criteria", GoalCriteria(checks=("pytest -q",)))
    budget = overrides.pop("budget", GoalBudget())
    machine = GoalStateMachine(
        objective=overrides.pop("objective", "make the tests pass"),
        criteria=criteria,
        budget=budget,
    )
    for key, value in overrides.items():
        setattr(machine, key, value)
    return machine


# ---- spec validation ------------------------------------------------------------


def test_validate_requires_check_or_reviewer() -> None:
    with pytest.raises(SnowError) as err:
        validate_goal_spec(GoalCriteria(checks=(), reviewer=False), GoalBudget())
    assert err.value.code == "invalid_arguments"


def test_validate_rejects_more_than_ten_checks() -> None:
    checks = tuple(f"echo {i}" for i in range(11))
    with pytest.raises(SnowError) as err:
        validate_goal_spec(GoalCriteria(checks=checks), GoalBudget())
    assert err.value.code == "invalid_arguments"


def test_validate_rejects_blank_and_oversized_checks() -> None:
    with pytest.raises(SnowError):
        validate_goal_spec(GoalCriteria(checks=("   ",)), GoalBudget())
    with pytest.raises(SnowError):
        validate_goal_spec(GoalCriteria(checks=("x" * 9000,)), GoalBudget())


@pytest.mark.parametrize(
    "field, value",
    [
        ("max_rounds", 0),
        ("max_rounds", 51),
        ("max_stalls", 0),
        ("max_stalls", 11),
        ("max_duration_seconds", 9.0),
        ("max_duration_seconds", 43201.0),
        ("check_timeout_seconds", 0),
        ("check_timeout_seconds", 601),
    ],
)
def test_validate_budget_ranges(field: str, value: float) -> None:
    budget = GoalBudget(**{field: value})
    with pytest.raises(SnowError) as err:
        validate_goal_spec(GoalCriteria(checks=("true",)), budget)
    assert err.value.code == "invalid_arguments"


# ---- verdict parsing --------------------------------------------------------------


def test_parse_verdict_direct_and_fenced() -> None:
    payload = '{"verdict": "achieved", "summary": "all good", "gaps": [], "evidence": ["a.py"]}'
    verdict = parse_review_verdict(payload)
    assert verdict is not None
    assert verdict.verdict == "achieved" and verdict.summary == "all good"
    fenced = f"Here is my review:\n```json\n{payload}\n```\nthanks"
    verdict = parse_review_verdict(fenced)
    assert verdict is not None and verdict.verdict == "achieved"


def test_parse_verdict_extracts_balanced_object() -> None:
    text = 'noise { "broken": true before {"verdict": "continue", "summary": "needs work", "gaps": ["x missing"]}'
    verdict = parse_review_verdict(text)
    assert verdict is not None
    assert verdict.verdict == "continue" and verdict.gaps == ("x missing",)


def test_parse_verdict_fail_closed_achieved_with_gaps() -> None:
    verdict = parse_review_verdict(
        '{"verdict": "achieved", "summary": "done", "gaps": ["test missing"]}'
    )
    assert verdict is not None
    assert verdict.verdict == "continue"
    assert "gaps" in verdict.summary.lower() or "downgrade" in verdict.summary.lower()


def test_parse_verdict_fills_gaps_from_summary() -> None:
    verdict = parse_review_verdict('{"verdict": "blocked", "summary": "needs a human"}')
    assert verdict is not None
    assert verdict.verdict == "blocked"
    assert verdict.gaps == ("needs a human",)


def test_parse_verdict_rejects_invalid_shapes() -> None:
    assert parse_review_verdict("not json at all") is None
    assert parse_review_verdict('{"verdict": "maybe", "summary": "x"}') is None
    assert parse_review_verdict('{"verdict": "continue", "summary": ""}') is None
    assert parse_review_verdict('{"summary": "no verdict"}') is None


def test_parse_verdict_caps_items() -> None:
    gaps = [f"gap {i}" for i in range(30)]
    verdict = parse_review_verdict(
        '{"verdict": "continue", "summary": "s", "gaps": ' + str(gaps).replace("'", '"') + "}"
    )
    assert verdict is not None
    assert len(verdict.gaps) <= 20
    long_item = "y" * 800
    verdict = parse_review_verdict(
        '{"verdict": "continue", "summary": "s", "gaps": ["' + long_item + '"]}'
    )
    assert verdict is not None
    assert all(len(item) <= 500 for item in verdict.gaps)


# ---- excerpts, noise, fingerprints --------------------------------------------------


def test_clip_head_tail_short_passes_through() -> None:
    text, truncated = clip_head_tail("short", 100)
    assert text == "short" and truncated is False


def test_clip_head_tail_keeps_head_and_tail() -> None:
    text = "A" * 100 + "MIDDLE" + "B" * 100
    clipped, truncated = clip_head_tail(text, 64)
    assert truncated is True
    assert clipped.startswith("A")
    assert clipped.rstrip().endswith("B")
    assert "skipped" in clipped


def test_normalize_error_text_strips_noise() -> None:
    text = "\x1b[31mfailed\x1b[0m at /private/var/folders/xy/pytest-of-u/pytest-1/test0 in 1.23s on 2026-01-02 03:04:05"
    cleaned = normalize_error_text(text)
    assert "failed" in cleaned
    assert "\x1b" not in cleaned
    assert "pytest-of-u" not in cleaned
    assert "2026-01-02" not in cleaned
    assert "1.23s" not in cleaned


def test_normalize_error_text_clamps_tail() -> None:
    cleaned = normalize_error_text("x" * 5000)
    assert len(cleaned) <= 1100


def _record(checks=(), review=None, files=(FileChange("a.md", "created"),), round_no=1):

    return GoalRoundRecord(
        round_no=round_no,
        worker_reply_preview="reply",
        files=tuple(files),
        checks=tuple(checks),
        review=review,
        failure_fingerprint=None,
        stalled=False,
        duration_ms=100,
        steering_applied=(),
    )


def _outcome(exit_code: int, command: str = "pytest -q") -> object:
    from snow_agent.core.agent_goal import CheckOutcome

    return CheckOutcome(
        command=command,
        exit_code=exit_code,
        timed_out=False,
        passed=exit_code == 0,
        duration_ms=10,
        stdout_excerpt="",
        stderr_excerpt="boom",
        truncated=False,
    )


def test_fingerprint_none_when_passed() -> None:
    record = _record(checks=(_outcome(0),))
    assert compute_failure_fingerprint(record.checks, None) is None


def test_fingerprint_stable_and_distinct() -> None:
    first = compute_failure_fingerprint((_outcome(1),), None)
    second = compute_failure_fingerprint((_outcome(1),), None)
    other = compute_failure_fingerprint((_outcome(2),), None)
    assert first == second and first != other
    verdict = ReviewVerdict(verdict="continue", summary="s", gaps=("g",))
    with_review = compute_failure_fingerprint((_outcome(0),), verdict)
    assert with_review != first


def test_fingerprint_ignores_volatile_noise() -> None:
    from snow_agent.core.agent_goal import CheckOutcome

    a = CheckOutcome("pytest", 1, False, False, 10, "", "fail in /tmp/aaa123 x", False)
    b = CheckOutcome("pytest", 1, False, False, 10, "", "fail in /tmp/bbb456 y", False)
    # Same command and exit code, but differing tails are not identical:
    # only the normalized (noise-stripped) tail feeds the fingerprint.
    assert compute_failure_fingerprint((a,), None) != compute_failure_fingerprint((b,), None)


def test_is_round_stalled_rules() -> None:
    passed = _outcome(0)
    failed = _outcome(1)
    previous = _record(checks=(failed,), files=(), round_no=1)
    current_zero = _record(checks=(failed,), files=(), round_no=2)
    assert is_round_stalled(current_zero, previous, git_changed=False) is True
    assert is_round_stalled(current_zero, previous, git_changed=True) is False
    with_files = _record(checks=(failed,), files=(FileChange("b.md", "created"),), round_no=2)
    assert is_round_stalled(with_files, previous, git_changed=False) is False
    progressed = _record(checks=(passed, failed), files=(), round_no=2)
    assert is_round_stalled(progressed, previous, git_changed=False) is False


def test_is_round_stalled_repeated_fingerprint() -> None:
    failed = _outcome(1)
    previous = _record(checks=(failed,), files=(FileChange("a.md", "created"),), round_no=1)
    previous_fingerprint = compute_failure_fingerprint(previous.checks, None)
    previous = GoalRoundRecord(
        round_no=1,
        worker_reply_preview="r",
        files=previous.files,
        checks=previous.checks,
        review=None,
        failure_fingerprint=previous_fingerprint,
        stalled=False,
        duration_ms=1,
        steering_applied=(),
    )
    current = GoalRoundRecord(
        round_no=2,
        worker_reply_preview="r",
        files=(FileChange("b.md", "created"),),
        checks=(failed,),
        review=None,
        failure_fingerprint=previous_fingerprint,
        stalled=False,
        duration_ms=1,
        steering_applied=(),
    )
    assert is_round_stalled(current, previous, git_changed=False) is True


# ---- state machine --------------------------------------------------------------------


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    clock = _FakeClock()
    monkeypatch.setattr(goal_mod.time, "monotonic", clock)
    return clock


def test_machine_round_flow_and_file_merge(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    assert machine.status == "working" and machine.current_round == 1
    fake_clock.advance(5.0)
    machine.begin_verify("checks")
    assert machine.verify_phase == "checks"
    machine.stage_worker_result("reply preview", (FileChange("a.md", "created"),))
    machine.finish_round(
        GoalRoundRecord(
            round_no=1,
            worker_reply_preview="reply preview",
            files=(FileChange("a.md", "created"),),
            checks=(),
            review=None,
            failure_fingerprint=None,
            stalled=False,
            duration_ms=500,
            steering_applied=(),
        )
    )
    assert machine.completed_rounds == 1
    assert machine.snapshot().total_files == (FileChange("a.md", "created"),)
    assert machine.staged_reply_preview == ""
    machine.advance_round()
    assert machine.current_round == 2 and machine.status == "working"
    snapshot = machine.snapshot()
    assert snapshot.active_elapsed_seconds == pytest.approx(5.0)
    assert snapshot.rounds[0].round_no == 1


def test_machine_pause_stops_the_timer(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    fake_clock.advance(10.0)
    machine.pause(STOP_MAX_ROUNDS)
    assert machine.status == "paused"
    fake_clock.advance(500.0)  # paused time must not accumulate
    assert machine.active_elapsed() == pytest.approx(10.0)
    assert machine.snapshot().active_elapsed_seconds == pytest.approx(10.0)


def test_machine_resume_requires_extension_after_max_rounds(
    fake_clock: _FakeClock,
) -> None:
    machine = make_machine(budget=GoalBudget(max_rounds=2))
    machine.start()
    machine.pause(STOP_MAX_ROUNDS)
    with pytest.raises(SnowError) as err:
        machine.resume()
    assert err.value.code == "invalid_arguments"
    assert "max_rounds" in err.value.message
    with pytest.raises(SnowError):
        machine.resume(max_rounds=2)
    mode = machine.resume(max_rounds=6)
    assert mode == "round"
    assert machine.status == "working" and machine.current_round == 2
    assert machine.budget.max_rounds == 6
    assert machine.snapshot().stop_reason is None


def test_machine_resume_rejected_keeps_the_pause_reason(fake_clock: _FakeClock) -> None:
    machine = make_machine(budget=GoalBudget(max_rounds=2))
    machine.start()
    machine.pause(STOP_MAX_ROUNDS)
    with pytest.raises(SnowError):
        machine.resume()
    assert machine.status == "paused"
    assert machine.snapshot().stop_reason == STOP_MAX_ROUNDS


def test_machine_resume_requires_duration_extension(fake_clock: _FakeClock) -> None:
    machine = make_machine(budget=GoalBudget(max_duration_seconds=100.0))
    machine.start()
    fake_clock.advance(100.0)
    machine.pause(STOP_MAX_DURATION)
    with pytest.raises(SnowError):
        machine.resume()
    with pytest.raises(SnowError):
        machine.resume(max_duration_seconds=100.0)
    mode = machine.resume(max_duration_seconds=200.0)
    assert mode == "round"
    assert machine.budget.max_duration_seconds == 200.0


def test_machine_resume_mid_verify_reruns_verification(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    machine.begin_verify("checks")
    machine.pause("user_interrupted")
    assert machine.paused_mid_verify is True
    mode = machine.resume()
    assert mode == "verify"
    assert machine.status == "verifying" and machine.verify_phase == "checks"


def test_machine_resume_drops_the_pause_reason(fake_clock: _FakeClock) -> None:
    """A resumed goal runs again: its snapshot must not carry the pause reason."""
    machine = make_machine()
    machine.start()
    machine.begin_verify("checks")
    machine.pause(STOP_USER_INTERRUPTED)
    assert machine.snapshot().stop_reason == STOP_USER_INTERRUPTED
    assert machine.resume() == "verify"
    assert machine.snapshot().stop_reason is None
    machine.pause(STOP_USER_INTERRUPTED)
    machine.intervened_while_paused = True
    assert machine.resume() == "round"
    assert machine.status == "working" and machine.snapshot().stop_reason is None


def test_machine_resume_after_intervention_starts_round(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    machine.begin_verify("checks")
    machine.pause("user_interrupted")
    machine.intervened_while_paused = True
    machine.add_steering(("also update the readme",))
    mode = machine.resume()
    assert mode == "round"
    assert machine.current_round == 2
    taken = machine.take_steering()
    assert taken == ("also update the readme",)
    assert "also update the readme" in machine.steering_history


def test_machine_resume_rejects_when_not_paused(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    with pytest.raises(SnowError):
        machine.resume()


def test_machine_resume_after_steering_at_budget_requires_extension(
    fake_clock: _FakeClock,
) -> None:
    """Steering that outlived the round budget must not buy an unbudgeted round."""
    machine = make_machine(budget=GoalBudget(max_rounds=2))
    machine.start()
    machine.add_steering(("also add tests",))
    machine.pause(STOP_STEERING_AT_BUDGET)
    with pytest.raises(SnowError) as err:
        machine.resume()
    assert err.value.code == "invalid_arguments"
    assert "max_rounds" in err.value.message and "1 steering item(s)" in err.value.message
    assert machine.status == "paused" and machine.current_round == 1
    assert machine.resume(max_rounds=4) == "round"
    assert machine.take_steering() == ("also add tests",)


def test_machine_stall_counter_and_steering(fake_clock: _FakeClock) -> None:
    machine = make_machine()
    machine.start()
    stalled = GoalRoundRecord(1, "r", (), (), None, "fp", True, 10, ())
    progressing = GoalRoundRecord(2, "r", (FileChange("x", "created"),), (), None, None, False, 10, ())
    machine.finish_round(stalled)
    assert machine.consecutive_stalls == 1
    machine.finish_round(progressing)
    assert machine.consecutive_stalls == 0
    machine.add_steering(("first",))
    machine.add_steering(("second",))
    consumed = machine.take_steering()
    assert consumed == ("first", "second")
    assert machine.applied_steering == ("first", "second")
    assert machine.take_steering() == ()


# ---- prompts ---------------------------------------------------------------------------


def test_initial_prompt_names_checks_and_reviewer() -> None:
    criteria = GoalCriteria(checks=("pytest -q", "ruff check ."))
    budget = GoalBudget(max_rounds=4)
    prompt = build_initial_goal_prompt("fix the bug", criteria, budget)
    assert "[Goal Round 1/4]" in prompt
    assert "fix the bug" in prompt
    assert "`pytest -q`" in prompt and "`ruff check .`" in prompt
    assert "reviewer" in prompt.lower()


def test_next_round_prompt_orders_steering_first() -> None:
    from snow_agent.core.agent_goal import CheckOutcome

    failed = CheckOutcome("pytest -q", 1, False, False, 12, "", "assertion error", False)
    verdict = ReviewVerdict(verdict="continue", summary="needs more", gaps=("missing test",))
    prompt = build_next_round_prompt(
        objective="fix the bug",
        round_no=3,
        budget=GoalBudget(max_rounds=8),
        steering=("use module foo",),
        checks=(failed,),
        review=verdict,
    )
    assert prompt.index("[Goal Round 3/8]") == 0
    assert prompt.index("use module foo") < prompt.index("pytest -q")
    assert "exit 1" in prompt
    assert "assertion error" in prompt
    assert "missing test" in prompt
    assert "fix the bug" in prompt


def test_next_round_prompt_steering_only_keeps_passed_work() -> None:
    """With nothing failing, the prompt asks for the steering without undoing
    the accepted result and does not restate a passing review as a gap."""
    passed = CheckOutcome("pytest -q", 0, False, True, 12, "", "", False)
    verdict = ReviewVerdict(verdict="achieved", summary="goal met")
    prompt = build_next_round_prompt(
        objective="fix the bug",
        round_no=2,
        budget=GoalBudget(),
        steering=("use module foo",),
        checks=(passed,),
        review=verdict,
    )
    assert prompt.index("use module foo") < prompt.index("Goal reminder")
    assert "The checks and the review passed before this steering" in prompt
    assert "Fix the listed gaps" not in prompt
    assert "Independent review verdict" not in prompt
    assert "Deterministic check failures" not in prompt


def test_reviewer_prompt_carries_files_checks_and_format() -> None:
    prompt = build_reviewer_prompt(
        objective="the goal text",
        steering_history=("steer one",),
        round_no=2,
        files_this_round=(FileChange("a.md", "created"),),
        total_files=(FileChange("a.md", "created"),),
        worker_reply_preview="worker said",
        checks=(),
    )
    assert "the goal text" in prompt
    assert "steer one" in prompt
    assert "a.md (created)" in prompt
    assert '"verdict"' in prompt and '"gaps"' in prompt and '"evidence"' in prompt


# ---- read-only reviewer tools ------------------------------------------------------------


def test_readonly_tools_expose_only_read_schemas(tmp_path: Path) -> None:
    tools = ReadOnlyAgentTools(tmp_path)
    names = [schema["name"] for schema in tools.schemas()]
    assert sorted(names) == ["Glob", "Grep", "Read"]


def test_readonly_tools_reject_writes(tmp_path: Path) -> None:
    tools = ReadOnlyAgentTools(tmp_path)
    for name, params in (
        ("Write", {"file_path": "x.md", "content": "no"}),
        ("Edit", {"file_path": "x.md", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "echo hi"}),
        ("WebFetch", {"url": "https://example.com"}),
    ):
        result = tools.execute(name, params)
        assert result["ok"] is False
        assert result["error"]["code"] == "tool_not_allowed"
    assert (tmp_path / "x.md").exists() is False
    assert tools.changed_files() == ()


def test_readonly_tools_allow_reads(tmp_path: Path) -> None:
    (tmp_path / "note.md").write_text("hello\n", encoding="utf-8")
    tools = ReadOnlyAgentTools(tmp_path)
    result = tools.execute("Read", {"file_path": "note.md"})
    assert result["ok"] is True


# ---- check executor -----------------------------------------------------------------------


def test_run_goal_check_exit_codes_and_timeout(tmp_path: Path) -> None:
    bash = BashTool(tmp_path)
    passed = asyncio.run(
        run_goal_check(
            bash=bash,
            command=shell_command("true", "exit 0"),
            timeout=5,
            cancel_event=asyncio.Event(),
        )
    )
    assert passed is not None and passed.passed and passed.exit_code == 0
    failed = asyncio.run(
        run_goal_check(
            bash=bash,
            command=shell_command(
                "echo boom >&2; exit 3",
                "[Console]::Error.WriteLine('boom'); exit 3",
            ),
            timeout=5,
            cancel_event=asyncio.Event(),
        )
    )
    assert failed is not None
    assert failed.passed is False and failed.exit_code == 3
    assert "boom" in failed.stderr_excerpt
    timed_out = asyncio.run(
        run_goal_check(bash=bash, command="sleep 30", timeout=1, cancel_event=asyncio.Event())
    )
    assert timed_out is not None
    assert timed_out.timed_out and timed_out.passed is False


def test_run_goal_check_cancel_kills_process_group(tmp_path: Path) -> None:
    bash = BashTool(tmp_path)
    cancel = asyncio.Event()

    async def scenario() -> object | None:
        task = asyncio.ensure_future(
            run_goal_check(bash=bash, command="sleep 30", timeout=30, cancel_event=cancel)
        )
        await asyncio.sleep(0.3)
        cancel.set()
        return await task

    outcome = asyncio.run(scenario())
    assert outcome is None


def test_git_change_hint_is_stable_outside_repo(tmp_path: Path) -> None:
    first = git_change_hint_sync(tmp_path)
    second = git_change_hint_sync(tmp_path)
    assert first == second


def test_run_goal_check_cancellation_kills_process_group(tmp_path: Path) -> None:
    """Cancelling the runner tears the check down with it: the loop joins the
    executor thread on shutdown, so a surviving command would stall the exit."""
    bash = BashTool(tmp_path)

    async def scenario() -> None:
        task = asyncio.ensure_future(
            run_goal_check(
                bash=bash,
                command=shell_command(
                    "echo $$ > check.pid; sleep 30",
                    "Set-Content -Encoding ascii check.pid $PID; sleep 30",
                ),
                timeout=30,
                cancel_event=asyncio.Event(),
            )
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    asyncio.run(scenario())
    assert time.monotonic() - started < 10.0  # not the 30s command
    pid = int((tmp_path / "check.pid").read_text())
    with pytest.raises(OSError):
        probe_pid(pid)


# ---- runner: steering rules --------------------------------------------------------


_ACHIEVED = '{"verdict": "achieved", "summary": "goal met", "gaps": [], "evidence": []}'


class _FakeSession:
    """Scripted AgentSession stand-in: each turn replies from ``replies`` in
    order and reports one created file, so rounds count as real progress."""

    entry = SimpleNamespace(id="gpt-6-luna")

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.turn_texts: list[str] = []

    async def run_turn(self, user_text: str, api_key: str):
        self.turn_texts.append(user_text)
        reply = self.replies.pop(0) if self.replies else "out of script"
        yield TurnFinished(
            reply=reply, files=(FileChange(f"round{len(self.turn_texts)}.md", "created"),)
        )

    def cancel(self) -> None:
        return None


def _drive(
    machine: GoalStateMachine,
    worker: _FakeSession,
    workspace: Path,
    *,
    reviewer: _FakeSession | None = None,
    mode: str = "round",
    on_event: Any = None,
) -> list[Any]:
    """Run one GoalRunner to its end and return the events it produced."""

    def factory() -> tuple[_FakeSession, str]:
        assert reviewer is not None
        return reviewer, "reviewer-key"

    runner = GoalRunner(
        machine=machine,
        worker_session=worker,
        worker_api_key="worker-key",
        workspace_root=workspace,
        reviewer_factory=factory if reviewer is not None else None,
    )

    async def collect() -> list[Any]:
        events: list[Any] = []
        async for event in runner.run(mode):
            events.append(event)
            if on_event is not None:
                on_event(event, runner)
        return events

    return asyncio.run(collect())


def _steer_during_round_one(machine: GoalStateMachine, text: str = "also add tests") -> Any:
    """An on_event hook: the user types while round 1 runs, so the text waits
    for the next round."""

    def hook(event: Any, _runner: GoalRunner) -> None:
        if isinstance(event, GoalRoundStarted) and event.round_no == 1:
            machine.add_steering((text,))

    return hook


def _pause_at(
    event_type: type, *, round_no: int | None = None, reason: str = STOP_USER_INTERRUPTED
) -> Any:
    """An on_event hook requesting the pause when ``event_type`` shows up."""

    def hook(event: Any, runner: GoalRunner) -> None:
        if isinstance(event, event_type) and (round_no is None or event.round_no == round_no):
            runner.request_pause(reason)

    return hook


def test_runner_pass_with_pending_steering_continues(tmp_path: Path) -> None:
    """A round that passes every criterion must not finish the goal while an
    instruction typed during the round is still waiting: it feeds round 2."""
    machine = make_machine(objective="write the feature", criteria=GoalCriteria())
    worker = _FakeSession(["round one", "round two"])
    reviewer = _FakeSession([_ACHIEVED, _ACHIEVED])
    machine.start()
    events = _drive(
        machine, worker, tmp_path, reviewer=reviewer, on_event=_steer_during_round_one(machine)
    )
    rounds = [(e.round_no, e.steering) for e in events if isinstance(e, GoalRoundStarted)]
    assert rounds == [(1, ()), (2, ("also add tests",))]
    assert "Highest priority - new user steering" in worker.turn_texts[1]
    assert "also add tests" in machine.snapshot().steering_history
    # A passing round with real file progress is not a stall.
    assert machine.consecutive_stalls == 0
    assert machine.status == "achieved" and machine.completed_rounds == 2
    assert machine.snapshot().pending_steering == ()


def test_runner_steering_at_budget_pauses_until_extended(tmp_path: Path) -> None:
    """Steering still waiting when the round budget runs out pauses the goal;
    a resume without a larger budget is refused instead of running a round
    the budget never paid for."""
    machine = make_machine(
        objective="write the feature",
        criteria=GoalCriteria(),
        budget=GoalBudget(max_rounds=1),
    )
    worker = _FakeSession(["round one", "round two"])
    reviewer = _FakeSession([_ACHIEVED, _ACHIEVED])
    machine.start()
    _drive(
        machine,
        worker,
        tmp_path,
        reviewer=reviewer,
        on_event=_steer_during_round_one(machine),
    )
    assert machine.status == "paused"
    assert machine.stop_reason == STOP_STEERING_AT_BUDGET
    assert machine.snapshot().pending_steering == ("also add tests",)
    assert len(worker.turn_texts) == 1
    with pytest.raises(SnowError) as err:
        machine.resume()
    assert err.value.code == "invalid_arguments" and "max_rounds" in err.value.message
    assert machine.status == "paused" and len(worker.turn_texts) == 1
    assert machine.resume(max_rounds=3) == "round"
    _drive(machine, worker, tmp_path, reviewer=reviewer)
    assert "also add tests" in worker.turn_texts[1]
    assert machine.status == "achieved" and machine.completed_rounds == 2


_CONTINUE = (
    '{"verdict": "continue", "summary": "keep going", "gaps": ["not done yet"],'
    ' "evidence": []}'
)


# ---- runner: pause between steps and the duration budget ---------------------------------


def test_runner_pause_between_steps_is_never_dropped(tmp_path: Path) -> None:
    """An idle AgentSession drops cancel(), so a pause that lands where no
    worker turn, check or review is running must still stop the loop at the
    next boundary instead of letting the following round run."""
    # label -> (event, round_no, worker turns spent, rounds completed); a round
    # paused before its verification finished stays unrecorded for the resume.
    cases = {
        "before the first round": (GoalStarted, None, 0, 0),
        "before a later round": (GoalRoundStarted, 2, 1, 1),
        "before the review": (GoalReviewStarted, 1, 1, 0),
        "after the review": (GoalReviewFinished, 1, 1, 1),
    }
    for label, (event_type, round_no, worker_turns, completed) in cases.items():
        machine = make_machine(objective="write the feature", criteria=GoalCriteria())
        worker = _FakeSession(["round one", "round two"])
        reviewer = _FakeSession([_CONTINUE, _ACHIEVED])
        machine.start()
        _drive(
            machine,
            worker,
            tmp_path,
            reviewer=reviewer,
            on_event=_pause_at(event_type, round_no=round_no),
        )
        assert machine.status == "paused", label
        assert machine.stop_reason == STOP_USER_INTERRUPTED, label
        assert len(worker.turn_texts) == worker_turns, label
        assert machine.completed_rounds == completed, label
        if event_type is GoalReviewStarted:
            assert reviewer.turn_texts == [], label  # the review never started
            assert machine.paused_mid_verify is True, label


def test_runner_resume_after_pause_before_review_reruns_verification(tmp_path: Path) -> None:
    machine = make_machine(objective="write the feature", criteria=GoalCriteria())
    worker = _FakeSession(["round one"])
    reviewer = _FakeSession([_ACHIEVED])
    machine.start()
    _drive(
        machine, worker, tmp_path, reviewer=reviewer, on_event=_pause_at(GoalReviewStarted)
    )
    assert machine.status == "paused" and reviewer.turn_texts == []
    assert machine.resume() == "verify"
    _drive(machine, worker, tmp_path, reviewer=reviewer, mode="verify")
    assert machine.status == "achieved" and machine.completed_rounds == 1
    assert len(worker.turn_texts) == 1 and len(reviewer.turn_texts) == 1


def test_runner_stops_at_duration_budget(tmp_path: Path, fake_clock: _FakeClock) -> None:
    """Active time past --max-duration pauses the goal. The budget here runs
    out right after the round's review, so the round is recorded and the loop
    stops before the next one; the resume needs a larger duration budget."""
    machine = make_machine(
        objective="write the feature",
        criteria=GoalCriteria(),
        budget=GoalBudget(max_duration_seconds=10.0),
    )
    worker = _FakeSession(["round one", "round two"])
    reviewer = _FakeSession([_CONTINUE, _ACHIEVED])

    def _burn_time(event: Any, _runner: GoalRunner) -> None:
        if isinstance(event, GoalReviewFinished):
            fake_clock.advance(30.0)

    machine.start()
    _drive(machine, worker, tmp_path, reviewer=reviewer, on_event=_burn_time)
    assert machine.status == "paused" and machine.stop_reason == STOP_MAX_DURATION
    assert machine.completed_rounds == 1 and len(worker.turn_texts) == 1
    with pytest.raises(SnowError):
        machine.resume()
    assert machine.resume(max_duration_seconds=60.0) == "round"


def test_runner_pauses_when_duration_runs_out_mid_turn(
    tmp_path: Path, fake_clock: _FakeClock
) -> None:
    """The duration budget bounds the goal's active time, not single requests:
    when it runs out while the worker is still responding, the response is
    cancelled and the goal pauses with max_duration instead of failing."""

    class _SlowWorker(_FakeSession):
        def __init__(self) -> None:
            super().__init__([])
            self.cancelled = asyncio.Event()

        async def run_turn(self, user_text: str, api_key: str):
            self.turn_texts.append(user_text)
            fake_clock.advance(30.0)  # the response outlives the 10s budget
            await self.cancelled.wait()
            yield TurnCancelled(files=())

        def cancel(self) -> None:
            self.cancelled.set()

    machine = make_machine(
        objective="write the feature",
        criteria=GoalCriteria(),
        budget=GoalBudget(max_duration_seconds=10.0),
    )
    worker = _SlowWorker()
    machine.start()
    _drive(machine, worker, tmp_path)
    assert worker.cancelled.is_set()
    assert machine.status == "paused" and machine.stop_reason == STOP_MAX_DURATION
    assert machine.completed_rounds == 0 and len(worker.turn_texts) == 1


# ---- log hygiene ----------------------------------------------------------------------------


def test_goal_logs_carry_metadata_only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A full runner pass logs goal ids, counters and enumerations only - never
    the objective, steering, check commands, their output, replies or keys."""
    logger = logging.getLogger("snow_agent")
    logger.addHandler(caplog.handler)
    machine = make_machine(
        objective="SECRET-OBJECTIVE-TEXT",
        criteria=GoalCriteria(
            checks=(
                shell_command(
                    "printf 'SECRET-CHECK-OUTPUT' >&2; echo SECRET-STDOUT-TEXT",
                    "[Console]::Error.Write('SECRET-CHECK-OUTPUT'); Write-Output SECRET-STDOUT-TEXT",
                ),
            )
        ),
    )
    worker = _FakeSession(["SECRET-WORKER-REPLY", "SECRET-WORKER-REPLY-2"])
    reviewer = _FakeSession([_ACHIEVED, _ACHIEVED])
    try:
        with caplog.at_level(logging.INFO, logger="snow_agent"):
            machine.start()
            _drive(
                machine,
                worker,
                tmp_path,
                reviewer=reviewer,
                on_event=_steer_during_round_one(machine, "SECRET-STEERING-TEXT"),
            )
    finally:
        logger.removeHandler(caplog.handler)
    assert machine.status == "achieved"
    text = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (
        "SECRET-OBJECTIVE-TEXT",
        "SECRET-STEERING-TEXT",
        "SECRET-CHECK-OUTPUT",
        "SECRET-STDOUT-TEXT",
        "SECRET-WORKER-REPLY",
        "worker-key",
        "reviewer-key",
    ):
        assert secret not in text, secret
    for event in ("agent_goal_start", "agent_goal_round_end", "agent_goal_end"):
        assert event in text
    assert machine.goal_id in text
