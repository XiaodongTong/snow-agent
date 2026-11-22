"""Delegation scenario matrix for the fake ``opencode`` CLI.

Mirrors the codex coverage of test_delegation_loop.py /
test_delegation_recovery.py for the OpenCode target: the real daemon,
workers and store run against the scripted fake ``opencode`` (NDJSON
``sessionID`` stream, ``-s <id>`` resume, stdin prompt; see conftest).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class OpenCodeHarness(JsonlAgentHarness):
    AGENT = "opencode"
    CONFIG_ENV = "SNOW_FAKE_OPENCODE_CONFIG"
    CONFIG_NAME = "fake-opencode-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_OPENCODE_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_OPENCODE_DUMP_PROMPTS"


harness = matrix.make_harness_fixture("fake_opencode_bin", OpenCodeHarness)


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


def test_agent_self_test_failure_blocks_then_resumes(harness, tmp_path: Path) -> None:
    matrix.agent_self_test_failure_blocks_then_resumes(harness, tmp_path)


def test_no_change_task_completes_without_commit(harness, tmp_path: Path) -> None:
    matrix.no_change_task_completes_without_commit(harness, tmp_path)


def test_invalid_commit_report_corrected_in_same_round(harness, tmp_path: Path) -> None:
    matrix.invalid_commit_report_corrected_in_same_round(harness, tmp_path)


def test_multi_repo_partial_commit_failure_resumes(harness, tmp_path: Path) -> None:
    matrix.multi_repo_partial_commit_failure_resumes(harness, tmp_path)


def test_worker_crash_agent_round_adopted_and_completes(harness, tmp_path: Path) -> None:
    matrix.worker_crash_agent_round_adopted_and_completes(harness, tmp_path)


def test_plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path: Path) -> None:
    matrix.plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path)


def test_submit_requires_daemon(
    snow_config: Path, fake_opencode_bin: Path
) -> None:
    matrix.submit_requires_daemon(snow_config, "opencode")


def test_invalid_implementation_report_corrected_in_same_round(harness, tmp_path: Path) -> None:
    matrix.invalid_implementation_report_corrected_in_same_round(harness, tmp_path)


def test_missing_commit_report_resumes_same_session(harness, tmp_path: Path) -> None:
    matrix.missing_commit_report_resumes_same_session(harness, tmp_path)


def test_free_workflow_runs_prompt_without_commit(harness, tmp_path: Path) -> None:
    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)
