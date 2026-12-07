"""Adapter contract tests for the fake ``opencode`` CLI.

Runs the real daemon, workers and store against the scripted fake ``opencode``
(NDJSON ``sessionID`` stream, ``-s <id>`` resume, stdin prompt; see conftest).
OpenCode stands for every target built on the shared ``JsonlProcess``: this
module pins the process contracts they all inherit (launch/resume argv and
session capture, failure diagnostics, zero-event continuation, cancel killing
the process group, worker-crash adoption, ``free``). Shared runtime
invariants live in ``test_delegation_loop.py`` and
``test_delegation_recovery.py``; the other targets only add the contracts
where their adapter differs from this one.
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
