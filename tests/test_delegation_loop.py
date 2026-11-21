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
import time
from pathlib import Path

import pytest

from snow_agent.core import services
from snow_agent.core.task_store import TaskStore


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
        self.prompt_dump_path = workdir / "fake-codex-prompts.txt"
        self.config: dict = {"projects": {}}
        self._write_config()
        os.environ["SNOW_FAKE_CODEX_CONFIG"] = str(self.config_path)
        os.environ["SNOW_FAKE_CODEX_DUMP_PROMPTS"] = str(self.prompt_dump_path)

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
            time.sleep(0.5)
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

    The config dir intentionally sits on a short path: the per-task unix
    socket must stay below the OS limit, and pytest's tmp tree is deeper
    than any real ~/.snow-agent layout.
    """
    config_dir = Path(f"/tmp/snow-agent-test-{os.getpid()}-{int(time.time() * 1000) % 100000}")
    config_dir.mkdir(parents=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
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


def test_missing_report_blocks_after_two_rounds(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["missing", "missing", "missing"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "blocked")
    assert final["error"]["code"] == "missing_report"
    store = harness.store()
    auto_rounds = [
        a for a in store.attempts_for(task_id, "implement") if a["kind"] == "missing_report"
    ]
    assert len(auto_rounds) == 2  # capped automatic continuation rounds
    # the follow-up task stays queued behind the blocked one
    second = harness.submit(repo, plan="plan D")
    view = harness.wait_for(second["task_id"], "queued", timeout_s=15)
    assert view["blocked_by"] == task_id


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


def test_cancel_running_leaves_residual_changes_blocked(
    harness: Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, commit_steps=["hang"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="commit")
    services.cancel_delegation(task_id)
    final = harness.wait_for(task_id, "blocked")
    assert final["error"]["code"] == "cancel_residual_changes"
    # manual cleanup: commit the validated changes ourselves
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "manual cleanup", cwd=repo)
    services.resume_delegation(task_id)
    final = harness.wait_for(task_id, "cancelled")
    assert final["commits"] == []  # cancelled task records no Snow commit


def test_agent_self_test_failure_blocks_then_resumes(
    harness: Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(
        repo,
        validation=[{"repo": str(repo), "argv": [sys.executable, "-c", "raise SystemExit(2)"]}],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "blocked")
    assert final["error"]["code"] == "agent_failed"
    # Fix the agent self-test, then resume the same session.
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


def test_agent_failure_blocks_task(harness: Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "blocked")
    assert final["error"]["code"] == "agent_failed"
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
    harness.wait_for(task_id, "completed")
    store = harness.store()
    assert (store.task_dir(task_id) / "rejected-implementation.json").exists()
    assert len(store.attempts_for(task_id, "implement")) == 1
    assert not store.steps_for(task_id, kind="validation_run")


def test_missing_commit_report_resumes_same_session(harness, tmp_path: Path) -> None:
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


def test_free_workflow_runs_prompt_without_commit(harness: Harness, tmp_path: Path) -> None:
    import _agent_matrix as matrix

    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)


def stop_agent_groups(harness: Harness, task_id: str) -> None:
    """Release persistent child processes created by the live-writer fixture."""
    from snow_agent.runtime.worker import Worker

    Worker(harness.store(), task_id)._stop_agent()
