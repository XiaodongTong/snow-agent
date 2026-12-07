"""Adapter contract tests for the fake ``agy`` CLI.

Runs the real daemon, workers and store against the scripted fake ``agy``
(``conversation_id`` top-level init/result events, ``--conversation <id>``
resume, prompt as the final ``-p`` argv value; see conftest). Antigravity
shares its process class with OpenCode, whose
``test_delegation_loop_opencode.py`` runs the inherited contracts; this module
pins what differs: its launch/resume argv, session capture and prompt channel,
and its ``SIGINT``-first stop sequence.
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


def test_cancel_running_stops_process_group(harness, tmp_path: Path) -> None:
    matrix.cancel_running_stops_process_group(harness, tmp_path)
