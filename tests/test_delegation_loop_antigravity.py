"""Delegation adapter contract tests for the fake ``agy`` CLI.

Runs the real daemon, workers and store against the scripted fake ``agy``
(``conversation_id`` top-level init/result events, ``--conversation <id>``
resume, prompt as the final ``-p`` argv value; see conftest). Shared runtime
invariants live in ``test_delegation_loop.py``, ``test_delegation_recovery.py``
and ``test_delegation_loop_opencode.py``; this module pins Antigravity's
launch/resume/failure/cancel/adoption/free contracts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class AntigravityHarness(JsonlAgentHarness):
    AGENT = "antigravity"
    CONFIG_ENV = "SNOW_FAKE_AGY_CONFIG"
    CONFIG_NAME = "fake-agy-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_AGY_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_AGY_DUMP_PROMPTS"


harness = matrix.make_harness_fixture("fake_agy_bin", AntigravityHarness)


def test_happy_path_single_repo(harness, tmp_path: Path) -> None:
    matrix.happy_path(harness, tmp_path)


def test_missing_report_auto_resume_same_session(harness, tmp_path: Path) -> None:
    matrix.missing_report_auto_resume_same_session(harness, tmp_path)


def test_agent_exit_one_blocks_with_stderr_tail(harness, tmp_path: Path) -> None:
    matrix.agent_exit_one_blocks_with_stderr_tail(harness, tmp_path)


def test_zero_event_round_gets_missing_report_continuation(
    harness, tmp_path: Path
) -> None:
    matrix.zero_event_round_gets_missing_report_continuation(harness, tmp_path)


def test_cancel_running_stops_process_group(harness, tmp_path: Path) -> None:
    matrix.cancel_running_stops_process_group(harness, tmp_path)


def test_worker_crash_agent_round_adopted_and_completes(harness, tmp_path: Path) -> None:
    matrix.worker_crash_agent_round_adopted_and_completes(harness, tmp_path)


def test_free_workflow_runs_prompt_without_commit(harness, tmp_path: Path) -> None:
    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)
