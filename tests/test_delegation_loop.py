"""End-to-end delegation loop tests with a fake codex on PATH.

These run the real daemon, real workers, real SQLite store and the real IPC
contract; only the agent binary is a scripted double (see conftest). They
prove the proposal's first-step guarantees: FIFO, persistence, stage reports,
missing-report rounds, cancellation and the controlled commit path.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import services, task_locks
from snow_agent.core.platform_ipc import endpoint_exists
from snow_agent.core.task_store import TaskStore

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


def make_short_config_dir(prefix: str = "snow-test-") -> Path:
    """Use the original in-task socket layout for short-path deployments."""
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp" if os.name != "nt" else None))


def inject_fast_test_timings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten daemon/worker polling and grace waits for deterministic fast E2E runs.

    Production defaults stay unchanged; child daemons and workers inherit these
    environment variables directly.
    """
    monkeypatch.setenv("SNOW_TASK_RETRY_DELAYS_S", "0.6,1.0")
    monkeypatch.setenv("SNOW_TASK_REPORT_GRACE_S", "2.0")
    monkeypatch.setenv("SNOW_DAEMON_TICK_S", "0.1")
    monkeypatch.setenv("SNOW_WORKER_POLL_S", "0.05")
    monkeypatch.setenv("SNOW_WORKER_LOCK_RETRY_S", "0.5")
    monkeypatch.setenv("SNOW_CREDENTIAL_RAPID_DELAY_S", "0.2")


def git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "test@snow.invalid", cwd=path)
    git("config", "user.name", "Snow Test", cwd=path)
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    return path


class Harness:
    """Drives one isolated snow-agent deployment with the fake codex."""

    def __init__(self, config_dir: Path, workdir: Path) -> None:
        self.config_dir = config_dir
        self.workdir = workdir
        self.config_path = workdir / "fake-codex-config.json"
        self.argv_dump_path = workdir / "fake-codex-argv-dump.txt"
        self.prompt_dump_path = workdir / "fake-codex-prompts.txt"
        self.config: dict = {"projects": {}}
        self._write_config()
        os.environ["SNOW_FAKE_CODEX_CONFIG"] = str(self.config_path)
        os.environ["SNOW_FAKE_CODEX_ARGV_DUMP"] = str(self.argv_dump_path)
        os.environ["SNOW_FAKE_CODEX_DUMP_PROMPTS"] = str(self.prompt_dump_path)
        # Same project map, so a second agent in one deployment can run.
        os.environ["SNOW_FAKE_OPENCODE_CONFIG"] = str(self.config_path)
        os.environ["SNOW_FAKE_OPENCODE_DUMP_PROMPTS"] = str(self.prompt_dump_path)

    def _write_config(self) -> None:
        self.config_path.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def add_project(
        self,
        repo: Path,
        *,
        implement_steps: list[str] | None = None,
        commit_steps: list[str] | None = None,
        preflight_steps: list[str] | None = None,
        files: list[dict] | None = None,
        changes: list[dict] | None = None,
        validation: list[dict] | None = None,
        no_change: bool = False,
        variants: dict[str, dict] | None = None,
    ) -> None:
        if files is None:
            files = [
                {
                    "repo": str(repo),
                    "path": "src/feature.py",
                    "content": "VALUE = 1\n",
                }
            ]
        if changes is None:
            changes = [{"repo": str(repo), "paths": ["src/feature.py"]}]
        if validation is None:
            validation = [
                {"repo": str(repo), "argv": [sys.executable, "-c", "print('tests ok')"]}
            ]
        self.config["projects"][str(repo)] = {
            "implement": {
                "files": files,
                "changes": changes,
                "validation": validation,
                "no_change": no_change,
                "adjustments": "checked against latest source; no adjustments needed",
            },
            "implement_steps": implement_steps or ["report"],
            "commit_steps": commit_steps or ["report"],
            "preflight_steps": preflight_steps or ["commit_pending"],
        }
        if variants:
            self.config["variants"] = variants
        self._write_config()

    def set_steps(
        self, repo: Path, *, implement: list[str] | None = None,
        commit: list[str] | None = None,
    ) -> None:
        project = self.config["projects"][str(repo)]
        if implement is not None:
            project["implement_steps"] = implement
        if commit is not None:
            project["commit_steps"] = commit
        self._write_config()

    def start_daemon(self) -> None:
        result = services.daemon_start()
        assert result.get("running") or result.get("started"), result

    def stop_daemon(self) -> None:
        services.daemon_stop()

    def submit(self, repo: Path, plan: str = "implement the plan", **kwargs) -> dict:
        return services.submit_delegation(
            cwd=str(repo), agent="codex", task=plan, **kwargs
        )

    def show(self, task_id: str) -> dict:
        return services.show_delegation(task_id)

    def wait_for(
        self,
        task_id: str,
        states: tuple[str, ...] | str,
        *,
        timeout_s: float = 90.0,
        stage: str | None = None,
    ) -> dict:
        if isinstance(states, str):
            states = (states,)
        deadline = time.monotonic() + timeout_s
        last: dict = {}
        while time.monotonic() < deadline:
            last = self.show(task_id)
            if last["state"] in states and (stage is None or last["stage"] == stage):
                return last
            time.sleep(0.1)
        raise AssertionError(
            f"task {task_id} did not reach {states}/{stage}; last: "
            + json.dumps(last, ensure_ascii=False, default=str)
        )

    def store(self) -> TaskStore:
        return TaskStore()


@pytest.fixture
def harness(
    tmp_path: Path, fake_codex_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> Harness:
    """One isolated deployment; stops the daemon after the test.

    Exercise short socket fallback throughout the shared lifecycle matrix,
    including worker adoption, cancellation and both evidence rounds.
    """
    config_dir = tmp_path / ("long-config-" * 6) / "state"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation"
    workdir.mkdir()
    instance = Harness(config_dir, workdir)
    instance.start_daemon()
    yield instance
    instance.stop_daemon()
    shutil.rmtree(config_dir, ignore_errors=True)


def test_happy_path_single_repo(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo)
    result = harness.submit(repo)
    task_id = result["task_id"]
    assert result["state"] == "queued"
    assert result["workflow"] == "coding"

    final = harness.wait_for(task_id, "completed")
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert git("status", "--porcelain", cwd=repo) == ""
    assert final["session"]["id"].startswith("fake-")
    assert final["commits"], final
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == head
    assert final["validation"][0]["status"] == "passed"
    assert final["plan_adjustments"]["no_change"] is False
    store = harness.store()
    assert len(os.fsencode(store.task_dir(task_id) / "task.sock")) >= 104
    assert len(os.fsencode(store.socket_path(task_id))) < 104
    log = (store.logs_dir / f"worker-{task_id}.log").read_text()
    assert "ipc_socket_path_too_long" not in log and "retry scheduled" not in log
    assert git("show", "-s", "--format=%s", "HEAD", cwd=repo).startswith("fake codex change")


def test_fifo_b_then_c_same_project(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    # per-plan variants: B lands on feature.py, C on feature2.py — deterministic
    # regardless of which round the daemon starts first
    harness.add_project(
        repo,
        variants={
            "plan B": {
                "files": [{"repo": str(repo), "path": "src/feature.py", "content": "VALUE = 1\n"}],
                "changes": [{"repo": str(repo), "paths": ["src/feature.py"]}],
            },
            "plan C": {
                "files": [{"repo": str(repo), "path": "src/feature2.py", "content": "VALUE = 2\n"}],
                "changes": [{"repo": str(repo), "paths": ["src/feature2.py"]}],
            },
        },
    )
    task_b = harness.submit(repo, plan="plan B")
    task_c = harness.submit(repo, plan="plan C")
    assert task_b["task_id"] != task_c["task_id"]

    # C is queued behind B while B holds the project's execution right
    view_c = harness.wait_for(task_c["task_id"], "queued", timeout_s=15)
    assert view_c["blocked_by"] == task_b["task_id"]
    assert view_c["queue_position"] == 1

    final_b = harness.wait_for(task_b["task_id"], "completed")
    final_c = harness.wait_for(task_c["task_id"], "completed")
    # B fully succeeded before C started: C's commit parent is B's head.
    assert final_c["commits"][0]["parent"] == final_b["commits"][0]["head"]
    # C used its own native session (independent context).
    assert final_b["session"]["id"] != final_c["session"]["id"]
    assert len(git("log", "--oneline", cwd=repo).splitlines()) >= 3


def test_serial_delegations_with_uncommitted_plan_docs_auto_commit_in_preflight(
    harness: Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    proposals = repo / "proposals"
    proposals.mkdir()
    (proposals / "01-plan-b.md").write_text("# Plan B\nImplement feature 1.\n", encoding="utf-8")
    (proposals / "02-plan-c.md").write_text("# Plan C\nImplement feature 2.\n", encoding="utf-8")
    harness.add_project(
        repo,
        variants={
            "Plan B": {
                "files": [{"repo": str(repo), "path": "src/feature.py", "content": "VALUE = 1\n"}],
                "changes": [{"repo": str(repo), "paths": ["src/feature.py"]}],
            },
            "Plan C": {
                "files": [{"repo": str(repo), "path": "src/feature2.py", "content": "VALUE = 2\n"}],
                "changes": [{"repo": str(repo), "paths": ["src/feature2.py"]}],
            },
        },
    )
    task_b = harness.submit(repo, plan="# Plan B\nImplement feature 1.\n")
    task_c = harness.submit(repo, plan="# Plan C\nImplement feature 2.\n")

    final_b = harness.wait_for(task_b["task_id"], "completed")
    final_c = harness.wait_for(task_c["task_id"], "completed")

    assert len(final_b["preflight_commits"]) == 1
    pre_commit = final_b["preflight_commits"][0]
    assert pre_commit["parent"] == baseline
    assert final_b["commits"][0]["parent"] == pre_commit["head"]
    assert final_c["preflight_commits"] == []
    assert final_c["commits"][0]["parent"] == final_b["commits"][0]["head"]
    assert git("status", "--porcelain", cwd=repo) == ""
    assert (proposals / "01-plan-b.md").is_file()
    assert (proposals / "02-plan-c.md").is_file()


def test_missing_report_auto_resume_same_session(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["missing", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    assert final["commits"]
    store = harness.store()
    attempts = store.attempts_for(task_id, "implement")
    kinds = [a["kind"] for a in attempts]
    assert kinds[0] == "start"
    assert "missing_report" in kinds
    rounds = [a["agent_pid"] for a in attempts]
    assert all(rounds), attempts


def test_missing_report_fails_after_budget_and_frees_queue(
    harness: Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["missing", "missing", "missing"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed")
    assert final["error"]["code"] == "missing_report"
    assert final["retry"]["attempts_used"] == 3
    store = harness.store()
    auto_rounds = [
        a for a in store.attempts_for(task_id, "implement") if a["kind"] == "missing_report"
    ]
    assert len(auto_rounds) == 2  # first execution plus at most two retries
    # failed frees the project queue: the follow-up task runs independently
    second = harness.submit(repo, plan="plan D")
    followup = harness.wait_for(second["task_id"], ("running", "completed"), timeout_s=30)
    assert followup["blocked_by"] is None


def test_first_failure_retries_within_budget_then_completes(
    harness: Harness, tmp_path: Path
) -> None:
    """Fail, fail, then succeed on the third bounded attempt."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail", "fail", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    store = harness.store()
    kinds = [a["kind"] for a in store.attempts_for(task_id, "implement")]
    assert kinds == ["start", "missing_report", "missing_report"]
    assert final["commits"]


def test_cancel_queued_task(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["hang"])
    first = harness.submit(repo, plan="blocking plan")
    second = harness.submit(repo, plan="queued plan")
    harness.wait_for(first["task_id"], "running", stage="implement")
    result = services.cancel_delegation(second["task_id"])
    assert result["cancelled_now"] is True
    view = harness.show(second["task_id"])
    assert view["state"] == "cancelled"
    services.cancel_delegation(first["task_id"])
    harness.wait_for(first["task_id"], ("blocked", "cancelled"))


def test_cancel_running_rolls_back_task_changes(
    harness: Harness, tmp_path: Path
) -> None:
    """Cancelling mid-commit stops the agent and rolls back the task's changes.

    The implementation report was accepted but the commit never happened, so
    the uncommitted files are this task's own unfinished work: the stop flow
    restores the worktree to the task's frozen baseline (which includes any
    finished commits) instead of leaving a dirty blocked task behind.
    """
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, commit_steps=["hang"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="commit")
    # the implementation wrote the feature file into the worktree
    assert (repo / "src" / "feature.py").exists()
    endpoint = harness.store().socket_path(task_id)
    assert endpoint_exists(endpoint)
    services.cancel_delegation(task_id)
    final = harness.wait_for(task_id, "cancelled")
    assert not endpoint.exists()
    assert final["commits"] == []  # cancelled task records no Snow commit
    assert git("status", "--porcelain", cwd=repo) == ""
    assert git("rev-parse", "HEAD", cwd=repo) == baseline  # no half-done commit
    assert not (repo / "src" / "feature.py").exists()  # task's file rolled back


def test_pause_running_rolls_back_and_frees_queue(
    harness: Harness, tmp_path: Path
) -> None:
    """Pause stops the round, rolls back task changes and frees the queue."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["hang"])
    first = harness.submit(repo, plan="blocking plan")
    second = harness.submit(repo, plan="queued plan")
    harness.wait_for(first["task_id"], "running", stage="implement")
    result = services.pause_delegation(first["task_id"])
    assert result["accepted"] is True
    paused = harness.wait_for(first["task_id"], "paused")
    assert paused["blocked_by"] is None
    assert paused["queue_position"] is None
    assert paused["next_steps"] and "task resume" in paused["next_steps"][0]
    # the follow-up task is no longer blocked by the paused one
    followup = harness.wait_for(second["task_id"], ("running", "completed"), timeout_s=30)
    assert followup["blocked_by"] != first["task_id"]


def test_agent_self_test_failure_fails_then_resumes(
    harness: Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(
        repo,
        validation=[{"repo": str(repo), "argv": [sys.executable, "-c", "raise SystemExit(2)"]}],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed")
    assert final["error"]["code"] == "agent_failed"
    assert final["retry"]["attempts_used"] == 3
    # Fix the agent self-test, then resume: a fresh recovery cycle completes.
    harness.set_steps(repo, implement=["report"])
    harness.config["projects"][str(repo)]["implement"]["validation"] = [
        {"repo": str(repo), "argv": [sys.executable, "-c", "print('fixed')"]}
    ]
    harness._write_config()
    services.resume_delegation(task_id)
    final = harness.wait_for(task_id, "completed")
    assert final["commits"]


def test_no_change_task_completes_without_commit(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(
        repo,
        files=[],
        changes=[],
        no_change=True,
        validation=[{"repo": str(repo), "argv": [sys.executable, "-c", "print('ok')"]}],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    # a no-change completion records the fact per repository, never a commit
    assert final["commits"] == [{"repo": str(repo), "no_change": True}]
    assert git("rev-parse", "HEAD", cwd=repo) == baseline


def test_invalid_commit_report_corrected_in_same_round(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(
        repo,
        commit_steps=["invalid_then_report"],
        implement_steps=["report"],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    store = harness.store()
    assert (store.task_dir(task_id) / "rejected-report.json").exists()
    assert len(store.attempts_for(task_id, "commit")) == 1
    assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)


def test_agent_failure_retries_then_fails(harness: Harness, tmp_path: Path) -> None:
    """A persistently failing agent exhausts the budget and parks in the failed state."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail", "fail", "fail"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed")
    assert final["error"]["code"] == "agent_failed"
    assert final["error"]["details"]["exit_code"] == 1
    assert final["retry"]["attempts_used"] == 3
    store = harness.store()
    assert len(store.attempts_for(task_id, "implement")) == 3
    assert git("status", "--porcelain", cwd=repo) == ""


def test_report_after_round_with_live_child_blocks(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["child_alive"])
    task_id = harness.submit(repo)["task_id"]
    try:
        final = harness.wait_for(task_id, "blocked")
        assert final["error"]["code"] == "agent_processes_alive"
    finally:
        stop_agent_groups(harness, task_id)


def test_submit_requires_daemon(snow_config: Path, fake_codex_bin: Path) -> None:
    repo = make_repo(snow_config.parent / "repo")
    with pytest.raises(Exception) as err:
        services.submit_delegation(cwd=str(repo), agent="codex", task="plan")
    assert "daemon_not_running" in str(err.value)


def test_idempotency_key_reuse(harness: Harness, tmp_path: Path) -> None:
    import re

    from snow_agent.core.errors import SnowError

    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo)
    first = harness.submit(repo, plan="same plan text", idempotency_key="issue-1")
    again = services.submit_delegation(
        cwd=str(repo), agent="codex", task="same plan text", idempotency_key="issue-1"
    )
    assert again["task_id"] == first["task_id"]
    with pytest.raises(SnowError) as err:
        services.submit_delegation(
            cwd=str(repo), agent="codex", task="a different plan", idempotency_key="issue-1"
        )
    assert err.value.code == "idempotency_conflict"
    assert re.match(r"t-[0-9a-f]{16}", first["task_id"])


def test_invalid_implementation_report_corrected_in_same_round(harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["invalid_implementation_then_report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    store = harness.store()
    assert (store.task_dir(task_id) / "rejected-implementation.json").exists()
    assert len(store.attempts_for(task_id, "implement")) == 1
    assert len(store.attempts_for(task_id, "commit")) == 1
    assert not store.steps_for(task_id, kind="validation_run")
    assert final["validation"][0]["source"] == "agent"


def test_missing_commit_report_resumes_same_session(harness, tmp_path: Path) -> None:
    import _agent_matrix as matrix

    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, commit_steps=["missing", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    store = harness.store()
    assert [a["kind"] for a in store.attempts_for(task_id, "commit")] == [
        "start", "missing_report",
    ]
    assert len(final["commits"]) == 1
    assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2
    # the commit continuation asks for the missing report and forbids code changes
    blocks = matrix.prompt_blocks(harness)
    assert "missing committed report" in blocks[2]
    assert "Do not modify code" in blocks[2]


def test_free_workflow_runs_prompt_without_commit(harness: Harness, tmp_path: Path) -> None:
    import _agent_matrix as matrix

    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)


def test_plan_secret_stays_out_of_logs_store_and_show(harness: Harness, tmp_path: Path) -> None:
    import _agent_matrix as matrix

    matrix.plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path)


def test_isolation_worktrees_land_on_the_original_branch(
    tmp_path: Path,
    fake_codex_bin: Path,
    fake_opencode_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two agents, two temp worktrees, one delivery branch that is not main.

    The second task stays behind the first until merge-back, then sees the
    first commit. main is left untouched.
    """
    config_dir = make_short_config_dir("snow-deliver-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation"
    workdir.mkdir()
    harness = Harness(config_dir, workdir)
    harness.start_daemon()
    try:
        origin = make_repo(tmp_path / "origin")
        main_head = git("rev-parse", "HEAD", cwd=origin)
        git("checkout", "-q", "-b", "feature", cwd=origin)
        (origin / "on-feature.txt").write_text("feature\n", encoding="utf-8")
        git("add", "-A", cwd=origin)
        git("commit", "-q", "-m", "feature", cwd=origin)
        wt1 = tmp_path / "wt1"
        wt2 = tmp_path / "wt2"
        git("worktree", "add", "-q", "-b", "iso-1", str(wt1), "feature", cwd=origin)
        git("worktree", "add", "-q", "-b", "iso-2", str(wt2), "feature", cwd=origin)
        harness.add_project(
            wt1,
            files=[{"repo": str(wt1), "path": "src/from_first.py", "content": "FIRST = 1\n"}],
            changes=[{"repo": str(wt1), "paths": ["src/from_first.py"]}],
        )
        harness.add_project(
            wt2,
            files=[{"repo": str(wt2), "path": "src/from_second.py", "content": "SECOND = 1\n"}],
            changes=[{"repo": str(wt2), "paths": ["src/from_second.py"]}],
        )
        first = harness.submit(wt1, deliver_from=str(origin), title="first delivery")
        second = services.submit_delegation(
            cwd=str(wt2),
            agent="opencode",
            task="implement the plan",
            deliver_from=str(origin),
            title="second delivery",
        )
        assert first["delivery"][0]["branch"] == "feature"
        assert second["delivery"][0]["branch"] == "feature"
        done1 = harness.wait_for(first["task_id"], "completed")
        done2 = harness.wait_for(second["task_id"], "completed")
        feature_head = git("rev-parse", "feature", cwd=origin)
        assert git("rev-parse", "main", cwd=origin) == main_head
        assert feature_head == done2["commits"][0]["head"]
        assert done2["commits"][0]["parent"] == done1["commits"][0]["head"]
        assert git("show", f"{feature_head}:src/from_first.py", cwd=origin) == "FIRST = 1"
        assert git("show", f"{feature_head}:src/from_second.py", cwd=origin) == "SECOND = 1"
        assert done1["delivery"][0]["landed_head"] == done1["commits"][0]["head"]
        assert done2["delivery"][0]["landed_head"] == feature_head
        assert harness.show(second["task_id"])["agent"] == "opencode"
    finally:
        harness.stop_daemon()
        shutil.rmtree(config_dir, ignore_errors=True)


def test_two_config_dirs_serialize_on_one_workspace(
    tmp_path: Path,
    fake_codex_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two daemons with different config directories queue behind one lock.

    Workspace locks live in the repository's git dir, so a second config
    directory's daemon cannot start a second worker on the same checkout: its
    task stays queued with the foreign holder named in the submit result, task
    show, task list and daemon status, and it starts only once the first task
    releases the workspace.
    """
    config_a = make_short_config_dir("snow-lock-a-")
    config_b = make_short_config_dir("snow-lock-b-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_a))
    inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation"
    workdir.mkdir()
    harness = Harness(config_a, workdir)
    repo = make_repo(tmp_path / "repo")
    # Task A's implement round keeps the workspace for a known time, long
    # enough for the whole waiting side of this test to be observed.
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 6.0
    harness._write_config()
    daemon_a = services.daemon_start()
    assert daemon_a["started"]
    store_a = TaskStore(config_a)
    store_b = TaskStore(config_b)
    holder_line = f"held by {config_a} (daemon pid {daemon_a['pid']}, task"
    try:
        submitted_a = harness.submit(repo)
        task_a = submitted_a["task_id"]
        harness.wait_for(task_a, "running", stage="implement")
        lock_dir = repo / ".git" / "snow-agent" / "locks"
        assert any(lock_dir.glob("proj-*.lock"))

        # The second daemon serves another config directory; both run side by
        # side, but only one worker may hold this workspace.
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_b))
        daemon_b = services.daemon_start()
        assert daemon_b["started"]
        assert daemon_b["pid"] != daemon_a["pid"]
        assert (daemon_b.get("occupied") or []) == []  # no task of B's yet

        submitted_b = harness.submit(repo)
        assert submitted_b["state"] == "queued"
        assert submitted_b["workspace_occupied"] == {
            "workspace": str(repo),
            "lock_path": str(task_locks.primary_lock_path("proj", str(repo))),
            "holder": {
                "config_dir": str(config_a),
                "daemon_pid": daemon_a["pid"],
                "task_id": task_a,
            },
        }
        assert "no action is needed" in submitted_b["next_steps"][-1]

        task_b = submitted_b["task_id"]
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            current = store_b.get_task(task_b)
            if current["blocked_reason"] == "workspace_occupied":
                break
            time.sleep(0.1)
        else:
            raise AssertionError("task B never recorded the foreign holder")
        assert current["state"] == "queued"
        record = json.loads(current["blocked_detail"])
        assert record["holder"]["task_id"] == task_a
        assert record["lock_path"] == str(task_locks.primary_lock_path("proj", str(repo)))

        # The same facts reach the waiting side's CLI, as text and as JSON.
        assert store_a.get_task(task_a)["state"] == "running"
        assert run_cli(["daemon", "status"]) == 0
        status_text = capsys.readouterr().out
        assert "workspaces held by another snow-agent config directory:" in status_text
        assert f"  {repo}" in status_text
        assert f"{holder_line} {task_a})" in status_text
        assert "they are not lost." in status_text
        assert run_cli(["daemon", "start"]) == 0
        start_text = capsys.readouterr().out
        assert f"Daemon already running (pid {daemon_b['pid']})." in start_text
        assert f"{holder_line} {task_a})" in start_text
        assert run_cli(["task", "show", task_b]) == 0
        show_text = capsys.readouterr().out
        assert f"workspace_occupied: {repo}" in show_text
        assert f"held by another snow-agent config directory: {config_a}" in show_text
        assert "no action is needed" in show_text
        assert "error:" not in show_text
        assert run_cli(["task", "list"]) == 0
        waiting_line = f"waiting for {config_a} (daemon pid {daemon_a['pid']}, task {task_a})"
        assert waiting_line in capsys.readouterr().out

        status_b = services.daemon_status()
        occupied_b = status_b.get("occupied") or []
        assert occupied_b == [
            {
                "workspace": str(repo),
                "holder": {
                    "config_dir": str(config_a),
                    "daemon_pid": daemon_a["pid"],
                    "task_id": task_a,
                },
                "task_ids": [task_b],
            }
        ]

        # A task of the same config directory holding the workspace is the
        # local queue's business and is not reported as foreign occupancy.
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_a))
        assert (services.daemon_status().get("occupied") or []) == []
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_b))

        # Task B delivers a different file: task A already committed
        # src/feature.py, so rewriting the same content would leave task B's
        # implement round with a clean workspace and a rejected report. Task
        # A's running round read the configuration at its own start; task B's
        # round reports at once instead of holding the workspace again.
        project = harness.config["projects"][str(repo)]
        project["implement_steps"] = ["report"]
        project["implement"]["files"] = [
            {"repo": str(repo), "path": "src/second.py", "content": "SECOND = 1\n"}
        ]
        project["implement"]["changes"] = [{"repo": str(repo), "paths": ["src/second.py"]}]
        harness._write_config()

        # While task A holds the workspace, task B never runs. The sample
        # count keeps this from passing once A has already finished.
        overlap_samples = 0
        while store_a.get_task(task_a)["state"] == "running":
            assert store_b.get_task(task_b)["state"] != "running"
            overlap_samples += 1
            time.sleep(0.1)
        assert overlap_samples >= 2, "task A ended before the overlap was observed"

        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_a))
        harness.wait_for(task_a, "completed")
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_b))
        harness.wait_for(task_b, "completed", timeout_s=60.0)
        final_b = harness.show(task_b)
        assert final_b.get("workspace_occupied") is None
        # The store proves the order: B's first claim is not earlier than A's end.
        assert store_b.get_task(task_b)["started_at"] >= store_a.get_task(task_a)["terminal_at"]
        assert git("status", "--porcelain", cwd=repo) == ""
        assert len(git("log", "--oneline", cwd=repo).splitlines()) == 3
    finally:
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_a))
        services.daemon_stop()
        monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_b))
        services.daemon_stop()
        shutil.rmtree(config_a, ignore_errors=True)
        shutil.rmtree(config_b, ignore_errors=True)


@pytest.mark.parametrize(
    ("workflow", "stage", "probe"),
    [
        ("free", "implement", {"trust": "prompt"}),
        ("coding", "preflight", {"trust": "error"}),
        ("coding", "commit", {"trust": "resume"}),
    ],
)
def test_codex_workspace_trust_fails_once_and_resumes(
    harness: Harness,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    workflow: str,
    stage: str,
    probe: dict[str, object],
) -> None:
    import _agent_matrix as matrix

    if workflow == "free":
        project = tmp_path / "plain project"
        project.mkdir()
        project = project.resolve()
    else:
        project = make_repo(tmp_path / "new project").resolve()
        if stage == "preflight":
            (project / "plan.md").write_text("pending plan", encoding="utf-8")
    harness.config["probe"] = probe
    harness.add_project(project, implement_steps=["noop" if workflow == "free" else "report"])
    task_id = harness.submit(project, workflow=workflow)["task_id"]
    failed = harness.wait_for(task_id, "failed", timeout_s=25)
    assert failed["stage"] == stage
    assert failed["error"]["code"] == "workspace_trust_required"
    assert "private-diagnostic" not in json.dumps(failed)
    assert failed["retry"]["attempts_used"] == 0
    assert failed["retry"]["next_attempt_at"] is None
    assert len(harness.store().attempts_for(task_id, stage)) == 1
    assert run_cli(["task", "show", task_id]) == 0
    output = capsys.readouterr().out
    assert str(project) in output
    assert "trust_level in ~/.codex/config.toml" in output
    assert "confirm directory trust" in output
    assert f"task resume {task_id}" in output
    launches = matrix.argv_lines(harness)
    assert launches
    assert all("--skip-git-repo-check" in args for args in launches)
    assert all("--trust" not in args for args in launches)
    if stage == "commit":
        assert len(launches) >= 2
        assert "resume" in launches[-1]

    harness.config["probe"] = {"quote_prompt": True}
    harness._write_config()
    assert run_cli(["task", "resume", task_id]) == 0
    assert harness.wait_for(task_id, "completed")["error"] is None
    final_launches = matrix.argv_lines(harness)
    assert all("--skip-git-repo-check" in args for args in final_launches)
    assert all("--trust" not in args for args in final_launches)


def stop_agent_groups(harness: Harness, task_id: str) -> None:
    """Release persistent child processes created by the live-writer fixture."""
    from snow_agent.runtime.worker import Worker

    Worker(harness.store(), task_id)._stop_agent()


def test_failed_commit_isolated_before_next_task_and_resumes_on_new_head(harness, tmp_path):
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, commit_steps=["fail"] * 3)
    first = harness.submit(repo)["task_id"]
    failed = harness.wait_for(first, "failed", timeout_s=50)
    assert failed["stage"] == "commit" and failed["saved_changes"]
    assert not (repo / "src" / "feature.py").exists()
    assert git("status", "--porcelain", cwd=repo) == ""
    harness.add_project(
        repo, files=[{"repo": str(repo), "path": "other.py", "content": "OTHER = 2\n"}],
        changes=[{"repo": str(repo), "paths": ["other.py"]}],
    )
    second = harness.submit(repo, plan="independent")["task_id"]
    done = harness.wait_for(second, "completed", timeout_s=35)
    assert done["preflight_commits"] == []
    assert git("diff", "--name-only", "HEAD^", "HEAD", cwd=repo) == "other.py"
    harness.add_project(repo)
    services.resume_delegation(first)
    resumed = harness.wait_for(first, ("completed", "failed"), timeout_s=40)
    assert resumed["state"] == "completed", resumed.get("error")
    assert git("diff", "--name-only", "HEAD^", "HEAD", cwd=repo) == "src/feature.py"
    assert (repo / "other.py").exists()
