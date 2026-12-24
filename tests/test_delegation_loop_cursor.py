"""Delegation adapter contract tests for the fake Cursor Agent CLI.

Runs the real daemon, workers and store against the scripted fake
``cursor-agent`` (``system/init`` + ``result`` stream-json events,
``--resume <id>``, positional prompt; see conftest). Shared runtime invariants
live in ``test_delegation_loop.py`` and ``test_delegation_recovery.py``, and
the inherited ``JsonlProcess`` contracts run once in
``test_delegation_loop_opencode.py``. This module pins Cursor's launch/resume
argv, plus what its ``_cursor_launch`` supervisor and stderr redaction change:
failure diagnostics, cancel killing the process group and worker-crash
adoption.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness
from snow_agent.cli.app import run_cli

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class CursorHarness(JsonlAgentHarness):
    AGENT = "cursor"
    CONFIG_ENV = "SNOW_FAKE_CURSOR_CONFIG"
    CONFIG_NAME = "fake-cursor-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_CURSOR_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_CURSOR_DUMP_PROMPTS"


class GrokHarness(CursorHarness):
    AGENT = "grok"


@pytest.fixture(params=[("fake_cursor_bin", CursorHarness), ("fake_grok_bin", GrokHarness)],
                ids=["legacy-cursor", "grok-build"])
def harness(request, tmp_path, monkeypatch):
    binary_fixture, harness_class = request.param
    request.getfixturevalue(binary_fixture)
    with matrix.deployment(harness_class, tmp_path, monkeypatch) as instance:
        yield instance


grok_harness = matrix.make_harness_fixture("fake_grok_bin", GrokHarness)


def test_happy_path_single_repo(harness, tmp_path: Path) -> None:
    matrix.happy_path(harness, tmp_path)


def test_agent_exit_one_blocks_with_redacted_diagnostic(harness, tmp_path: Path) -> None:
    matrix.agent_exit_one_blocks_with_stderr_tail(
        harness, tmp_path, stderr_message="Grok Build / Cursor Agent CLI wrote to stderr"
    )


@pytest.mark.parametrize("agent", ["grok", "grok-build"])
def test_cli_alias_submission_and_rejected_task_dir(grok_harness, tmp_path, capsys, agent):
    repo = matrix.make_repo(tmp_path / "repo")
    grok_harness.add_project(repo, implement_steps=["noop"])
    grok_harness.config["probe"] = {"reject_add_dir": True}
    grok_harness._write_config()
    assert run_cli([
        "delegate", "submit", "--agent", agent, "--cwd", str(repo),
        "--title", "Inspect workspace", "--task", "Inspect the workspace",
        "--workflow", "free", "--json",
    ]) == 0
    task_id = json.loads(capsys.readouterr().out)["task_id"]
    final = grok_harness.wait_for(task_id, "completed")
    assert final["agent"] == agent
    assert final["session"]["native_viewer"].startswith("grok --resume ")
    assert "cursor-agent --resume" in final["session"]["view_hint"]
    assert run_cli(["task", "list", "--type", "history", "--json"]) == 0
    assert any(
        item["task_id"] == task_id and item["agent"] == agent
        for item in json.loads(capsys.readouterr().out)["tasks"]
    )
    first, second = matrix.argv_lines(grok_harness)
    assert first[-3] == "--add-dir"
    assert second == first[:-3] + first[-1:]


def test_cancel_running_stops_process_group(harness, tmp_path: Path) -> None:
    matrix.cancel_running_stops_process_group(harness, tmp_path)


def test_worker_crash_agent_round_adopted_and_completes(harness, tmp_path: Path) -> None:
    matrix.worker_crash_agent_round_adopted_and_completes(harness, tmp_path)


@pytest.mark.parametrize(
    ("workflow", "stage", "probe"),
    [
        ("free", "implement", {"reject_add_dir": "untrusted", "trust": "prompt"}),
        ("coding", "preflight", {"trust": "error"}),
        ("coding", "commit", {"trust": "resume"}),
    ],
)
def test_workspace_trust_pauses_once_and_resumes(
    grok_harness, tmp_path, capsys, workflow, stage, probe
):
    repo = matrix.make_repo(tmp_path / "new project")
    if stage == "preflight":
        (repo / "plan.md").write_text("pending plan")
    grok_harness.config["probe"] = probe
    grok_harness.add_project(repo, implement_steps=["noop" if workflow == "free" else "report"])
    task_id = grok_harness.submit(repo, workflow=workflow)["task_id"]
    paused = grok_harness.wait_for(task_id, "paused", timeout_s=25)
    assert paused["stage"] == stage
    assert paused["error"]["code"] == "workspace_trust_required"
    assert "private-diagnostic" not in json.dumps(paused)
    assert paused["retry"]["attempts_used"] == 0
    assert paused["retry"]["next_attempt_at"] is None
    assert len(grok_harness.store().attempts_for(task_id, stage)) == 1
    assert run_cli(["task", "show", task_id]) == 0
    output = capsys.readouterr().out
    assert str(repo) in output and "confirm directory trust" in output
    assert f"task resume {task_id}" in output
    launches = matrix.argv_lines(grok_harness)
    assert all("--trust" in args for args in launches)
    if workflow == "free":
        first, second = launches
        assert first[-3] == "--add-dir" and second == first[:-3] + first[-1:]
    if stage == "commit":
        assert "--resume" in launches[-1] and "--add-dir" not in launches[-1]

    grok_harness.config["probe"] = {"quote_prompt": True}
    grok_harness._write_config()
    assert run_cli(["task", "resume", task_id]) == 0
    assert grok_harness.wait_for(task_id, "completed")["error"] is None
