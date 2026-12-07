"""Adapter contract tests for the fake ``claude`` CLI.

Runs the real daemon, workers and store against the scripted fake ``claude``
(stream-json system/init + result events, ``--resume <id>``, stdin prompt; see
conftest). Claude Code shares every process-level contract with OpenCode (same
``JsonlProcess``, stop sequence and stdin prompt channel); those run once in
``test_delegation_loop_opencode.py``. This module pins what differs: its
launch/resume argv, session capture and prompt channel.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class ClaudeCodeHarness(JsonlAgentHarness):
    AGENT = "claude-code"
    CONFIG_ENV = "SNOW_FAKE_CLAUDE_CONFIG"
    CONFIG_NAME = "fake-claude-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_CLAUDE_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_CLAUDE_DUMP_PROMPTS"


harness = matrix.make_harness_fixture("fake_claude_bin", ClaudeCodeHarness)


def test_happy_path_single_repo(harness, tmp_path: Path) -> None:
    matrix.happy_path(harness, tmp_path)
