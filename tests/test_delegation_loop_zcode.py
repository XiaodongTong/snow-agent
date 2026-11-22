"""Delegation scenario matrix for the fake ZCode bundled CLI.

Mirrors the codex coverage of test_delegation_loop.py /
test_delegation_recovery.py for the ZCode target: the real daemon, workers
and store run against the scripted fake ``node <zcode.cjs>`` (single stdout
envelope, ``--resume <id>``, ``--attach`` plan snapshot, argv prompt; see
conftest).
"""

from __future__ import annotations

from pathlib import Path

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness


class ZCodeHarness(JsonlAgentHarness):
    AGENT = "zcode"
    CONFIG_ENV = "SNOW_FAKE_ZCODE_CONFIG"
    CONFIG_NAME = "fake-zcode-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_ZCODE_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_ZCODE_DUMP_PROMPTS"


harness = matrix.make_harness_fixture("fake_zcode_bin", ZCodeHarness)


def test_happy_path_single_repo(harness, tmp_path: Path) -> None:
    matrix.happy_path(harness, tmp_path)


def test_fifo_b_then_c_same_project(harness, tmp_path: Path) -> None:
    matrix.fifo_b_then_c_same_project(harness, tmp_path)


def test_missing_report_auto_resume_same_session(harness, tmp_path: Path) -> None:
    matrix.missing_report_auto_resume_same_session(harness, tmp_path)


def test_duplicate_commit_report_does_not_commit_twice(
    harness, tmp_path: Path
) -> None:
    matrix.duplicate_commit_report_does_not_commit_twice(harness, tmp_path)


def test_late_report_within_grace_is_accepted(harness, tmp_path: Path) -> None:
    matrix.late_report_within_grace_is_accepted(harness, tmp_path)


def test_late_report_after_grace_is_rejected_stale(harness, tmp_path: Path) -> None:
    matrix.late_report_after_grace_is_rejected_stale(harness, tmp_path)


def test_report_after_round_with_live_child_blocks(harness, tmp_path: Path) -> None:
    matrix.report_after_round_with_live_child_blocks(harness, tmp_path)


def test_agent_exit_one_blocks_with_stderr_tail(harness, tmp_path: Path) -> None:
    matrix.agent_exit_one_blocks_with_stderr_tail(harness, tmp_path)


def test_zero_event_round_gets_missing_report_continuation(
    harness, tmp_path: Path
) -> None:
    matrix.zero_event_round_gets_missing_report_continuation(harness, tmp_path)


def test_zero_event_rounds_exhaust_budget_block(harness, tmp_path: Path) -> None:
    matrix.zero_event_rounds_exhaust_budget_block(harness, tmp_path)


def test_cancel_queued_task(harness, tmp_path: Path) -> None:
    matrix.cancel_queued_task(harness, tmp_path)


def test_cancel_running_stops_process_group(harness, tmp_path: Path) -> None:
    matrix.cancel_running_stops_process_group(harness, tmp_path)


def test_agent_self_test_failure_without_session_blocks_resume(harness, tmp_path: Path) -> None:
    matrix.agent_self_test_failure_blocks_then_resumes(harness, tmp_path)


def test_no_change_task_completes_without_commit(harness, tmp_path: Path) -> None:
    matrix.no_change_task_completes_without_commit(harness, tmp_path)


def test_invalid_commit_report_corrected_in_same_round(harness, tmp_path: Path) -> None:
    matrix.invalid_commit_report_corrected_in_same_round(harness, tmp_path)


def test_multi_repo_partial_commit_failure_resumes(harness, tmp_path: Path) -> None:
    matrix.multi_repo_partial_commit_failure_resumes(harness, tmp_path)


def test_worker_crash_envelope_agent_commits_with_new_session(
    harness, tmp_path: Path
) -> None:
    matrix.worker_crash_envelope_agent_commits_with_new_session(harness, tmp_path)


def test_plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path: Path) -> None:
    matrix.plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path)


def test_submit_requires_daemon(
    snow_config: Path, fake_zcode_bin: Path
) -> None:
    matrix.submit_requires_daemon(snow_config, "zcode")


def test_launch_argv_exact_paths(harness, tmp_path: Path) -> None:
    """The bundle CLI receives the repo as --cwd and the plan as --attach."""
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo)
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "completed")
    store = harness.store()
    session = matrix.fake_session_id(store, task_id)
    lines = matrix.argv_lines(harness)
    assert len(lines) == 2
    matrix.assert_round_argv(
        harness, lines[0], resumed=False, session_id=None,
        cwd=repo, attach=store.task_dir(task_id) / "input.md",
    )
    matrix.assert_round_argv(
        harness, lines[1], resumed=True, session_id=session, cwd=repo,
    )


def test_zero_event_round_carries_no_envelope_session(harness, tmp_path: Path) -> None:
    """A killed/empty round never announces a session (no envelope on stdout)."""
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["zero_events", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["commits"]
    # the fresh continuation launched without --resume: nothing to resume from
    lines = matrix.argv_lines(harness)
    assert "--resume" not in lines[0]
    assert "--resume" not in lines[1]
    matrix.assert_round_argv(
        harness, lines[2], resumed=True,
        session_id=matrix.fake_session_id(harness.store(), task_id),
    )


def test_invalid_implementation_report_corrected_in_same_round(harness, tmp_path: Path) -> None:
    matrix.invalid_implementation_report_corrected_in_same_round(harness, tmp_path)


def test_missing_commit_report_resumes_same_session(harness, tmp_path: Path) -> None:
    matrix.missing_commit_report_resumes_same_session(harness, tmp_path)


def test_free_workflow_runs_prompt_without_commit(harness, tmp_path: Path) -> None:
    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)
