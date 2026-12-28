"""Worker-crash recovery, multi-repo and overlapping-repository scenarios.

These run the real daemon, real workers and the real store; only the agent
is the scripted double from conftest. They prove the proposal's recovery
table: a crashed worker is replaced within seconds, a live agent round is
adopted instead of re-launched, a committed-but-unrecorded commit is matched
from git without a second commit, partial multi-repo failures only resume the
unfinished repository, overlapping repositories never run concurrently, late
reports are rejected as stale and a daemon restart never touches a running
worker.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

import test_delegation_loop as loop
from snow_agent.core import delegation, services, task_git
from snow_agent.core import platform_proc as pp
from snow_agent.core.errors import SnowError
from snow_agent.core.task_store import TaskStore, sha256_hex
from snow_agent.core.util import group_alive, process_alive, process_start_time
from snow_agent.runtime import daemon as task_daemon
from test_delegation_loop import git, make_repo

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]

harness = loop.harness  # reuse the delegation harness fixture verbatim

DEAD_PID = 999999
DEAD_STARTED_AT = "Wed Dec 31 00:00:00 2025"
EXPIRED_STAGE_DEADLINE = "2000-01-01T00:00:00+00:00"



def _kill_agent(pid):
    if pp.WINDOWS:
        pp.stop_verified_tree(pid, pp.windows_start_time(pid))
    else:
        os.killpg(pid, signal.SIGKILL)


def wait_for_session(store: TaskStore, task_id: str, timeout_s: float = 20.0) -> dict:
    """The agent session is persisted as soon as the round announces it."""
    deadline = time.monotonic() + timeout_s
    task: dict = {}
    while time.monotonic() < deadline:
        task = store.get_task(task_id)
        if task.get("session_id"):
            return task
        time.sleep(0.1)
    raise AssertionError(f"session id was never persisted for {task_id}: {task}")


def wait_worker_replaced(
    harness: loop.Harness, task_id: str, old_pid: int, timeout_s: float = 30.0
) -> dict:
    store = harness.store()
    deadline = time.monotonic() + timeout_s
    task: dict = {}
    while time.monotonic() < deadline:
        task = store.get_task(task_id)
        if (
            task["state"] == "running"
            and task.get("worker_pid")
            and task["worker_pid"] != old_pid
        ):
            return task
        time.sleep(0.3)
    raise AssertionError(
        f"crashed worker {old_pid} was not replaced for {task_id}; last: {task}"
    )


def kill_worker(task: dict) -> None:
    os.kill(task["worker_pid"], pp.STOP_KILL)


# ---- worker crash while the agent round is still running -----------------------


def test_worker_crash_agent_round_adopted_and_completes(
    harness: loop.Harness, tmp_path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    # keep the first round open long enough to crash the worker inside it
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 10
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    task = wait_for_session(store, task_id)
    old_worker = task["worker_pid"]
    attempt_one = store.active_attempt(task_id, "implement")
    # A replacement worker may adopt a round persisted by an older release.
    store.update_attempt(attempt_one["attempt_id"], deadline_at=EXPIRED_STAGE_DEADLINE)
    kill_worker(task)

    wait_worker_replaced(harness, task_id, old_worker)
    assert process_alive(old_worker) is False
    time.sleep(1.5)  # the new worker settles on adopt-vs-relaunch
    attempt = store.active_attempt(task_id, "implement")
    assert attempt["attempt_id"] == attempt_one["attempt_id"]
    assert attempt["agent_pid"] == attempt_one["agent_pid"]

    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == head
    # the adopted round finished; no second implement round was launched
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == ["start"]
    # the commit stage resumed the same native session
    fake_session = (store.task_dir(task_id) / "fake-session-id").read_text().strip()
    assert final["session"]["id"] == fake_session


def test_worker_crash_then_agent_exit_runs_missing_report_round(
    harness: loop.Harness, tmp_path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, implement_steps=["hang", "report"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    task = wait_for_session(store, task_id)
    old_worker = task["worker_pid"]
    attempt_one = store.active_attempt(task_id, "implement")
    kill_worker(task)

    wait_worker_replaced(harness, task_id, old_worker)
    time.sleep(1.5)
    attempt = store.active_attempt(task_id, "implement")
    assert attempt["attempt_id"] == attempt_one["attempt_id"]
    assert attempt["agent_pid"] == attempt_one["agent_pid"]
    # stop the hung agent; the adopting worker observes the exit and continues
    _kill_agent(attempt["agent_pid"])

    final = harness.wait_for(task_id, "completed", timeout_s=150)
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == head
    # the hung round ended without a report, so one automatic continuation
    # round resumed the same session and completed the stage
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == [
        "start",
        "missing_report",
    ]
    assert [a["kind"] for a in store.attempts_for(task_id, "commit")] == ["start"]
    fake_session = (store.task_dir(task_id) / "fake-session-id").read_text().strip()
    assert final["session"]["id"] == fake_session


def test_externally_killed_agent_retries_then_fails(harness: loop.Harness, tmp_path) -> None:
    """A worker-owned round that is killed from outside is a failed execution."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["hang", "hang", "hang"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    wait_for_session(store, task_id)
    # every retry round hangs too: kill each live round until the budget is spent
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        task = store.get_task(task_id)
        if task["state"] == "failed":
            break
        attempt = store.active_attempt(task_id, "implement")
        if (
            task["state"] == "running"
            and attempt
            and attempt.get("agent_pid")
            and group_alive(int(attempt["agent_pid"]))
        ):
            try:
                _kill_agent(int(attempt["agent_pid"]))
            except (ProcessLookupError, PermissionError):
                pass  # the group ended (or was recycled) between check and kill
        time.sleep(0.3)
    final = harness.wait_for(task_id, "failed", timeout_s=10)
    assert final["error"]["code"] == "agent_failed"
    assert final["error"]["details"]["stage"] == "implement"
    assert final["error"]["details"]["exit_code"] == -9
    # the bounded budget covered the killed round plus two automatic retries
    kinds = [a["kind"] for a in store.attempts_for(task_id, "implement")]
    assert kinds == ["start", "missing_report", "missing_report"]


def test_resume_legacy_stage_deadline_without_native_session(
    harness: loop.Harness, tmp_path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo)
    harness.stop_daemon()
    store = harness.store()
    task_id = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="implement the plan",
        idempotency_key="legacy-stage-deadline", store=store,
    )["task_id"]
    store.freeze_repos(
        task_id,
        [vars(item) for item in task_git.discover_repos(repo)],
    )
    attempt = store.create_attempt(task_id, "implement", "start")
    store.update_attempt(attempt["attempt_id"], deadline_at=EXPIRED_STAGE_DEADLINE)
    store.update_task(task_id, state="blocked", stage="implement", blocked_reason="stage_deadline")

    result = services.resume_delegation(task_id)
    assert result["state"] == "queued"
    assert result["stage"] == "implement"
    harness.start_daemon()

    final = harness.wait_for(task_id, "completed")
    assert final["session"]["id"]
    assert final["error"] is None
    original, resumed = store.attempts_for(task_id, "implement")
    assert original["deadline_at"] == EXPIRED_STAGE_DEADLINE
    assert resumed["deadline_at"] is None
    assert resumed["kind"] == "resume"


# ---- verify_task decision table (no daemon needed) -----------------------------


def _queued_task(store: TaskStore, key: str) -> str:
    task = store.create_task(
        project_key=key,
        agent="codex",
        workflow="coding",
        input_path="i",
        input_sha256=key,
        idempotency_key=key,
        fingerprint="f-" + key,
    )
    return task["task_id"]


def test_verify_task_decision_table(snow_config) -> None:
    store = TaskStore()
    store.init()
    worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    worker_started = process_start_time(worker.pid)
    try:
        # live worker: hold - the owner is still executing
        hold_id = _queued_task(store, "/hold")
        store.update_task(
            hold_id,
            state="running",
            stage="implement",
            worker_pid=worker.pid,
            worker_started_at=worker_started,
        )
        verdict = delegation.verify_task(store.get_task(hold_id), store=store)
        assert verdict["action"] == "hold"

        # dead worker, live agent round: requeue so the next worker adopts it
        adopt_id = _queued_task(store, "/adopt")
        store.update_task(
            adopt_id,
            state="running",
            stage="implement",
            worker_pid=DEAD_PID,
            worker_started_at=DEAD_STARTED_AT,
        )
        attempt = store.create_attempt(adopt_id, "implement", "start")
        store.update_attempt(
            attempt["attempt_id"],
            agent_pid=worker.pid,
            agent_started_at=worker_started,
        )
        verdict = delegation.verify_task(store.get_task(adopt_id), store=store)
        assert verdict["action"] == "requeue"
        assert verdict["stage"] == "implement"
        assert "re-attaches" in verdict["reason"]

        # dead worker, dead agent, no report but a session: missing-report round
        missing_id = _queued_task(store, "/missing")
        store.update_task(
            missing_id,
            state="running",
            stage="implement",
            session_id="fake-session",
            worker_pid=DEAD_PID,
            worker_started_at=DEAD_STARTED_AT,
        )
        attempt = store.create_attempt(missing_id, "implement", "start")
        store.update_attempt(attempt["attempt_id"], deadline_at=EXPIRED_STAGE_DEADLINE)
        verdict = delegation.verify_task(store.get_task(missing_id), store=store)
        assert verdict["action"] == "requeue"
        assert verdict["stage"] == "implement"
        assert "missing" in verdict["reason"]

        # the shared retry budget is spent: recovery parks the task in the failed state
        store.update_task(missing_id, attempt_count=3)
        verdict = delegation.verify_task(store.get_task(missing_id), store=store)
        assert verdict["action"] == "failed"
        assert verdict["reason"] == "retry_budget_exhausted"
        store.update_task(missing_id, attempt_count=0)

        # dead worker, dead agent, no session: a new session continues the stage
        nosession_id = _queued_task(store, "/nosession")
        store.update_task(
            nosession_id,
            state="running",
            stage="implement",
            worker_pid=DEAD_PID,
            worker_started_at=DEAD_STARTED_AT,
        )
        store.create_attempt(nosession_id, "implement", "start")
        verdict = delegation.verify_task(store.get_task(nosession_id), store=store)
        assert verdict["action"] == "requeue"
        assert verdict["stage"] == "implement"
        assert "new session" in verdict["reason"]

        # dead worker before any agent round: restart the stage
        fresh_id = _queued_task(store, "/fresh")
        store.update_task(
            fresh_id,
            state="running",
            stage="implement",
            worker_pid=DEAD_PID,
            worker_started_at=DEAD_STARTED_AT,
        )
        verdict = delegation.verify_task(store.get_task(fresh_id), store=store)
        assert verdict == {
            "action": "requeue",
            "stage": "implement",
            "reason": "no agent round ever started; restart the stage",
        }
    finally:
        worker.kill()
        worker.wait()


def test_verify_task_recovers_commit_after_crash(snow_config, tmp_path) -> None:
    """A commit that exists in git but was never recorded is matched exactly."""
    repo = make_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    snapshot = task_git.snapshot_repo(repo)
    git_dir, common_dir = task_git.repo_identity(repo)
    store = TaskStore()
    store.init()
    task_id = _queued_task(store, str(repo))
    store.freeze_repos(
        task_id,
        [
            {
                "repo_path": str(repo),
                "git_dir": git_dir,
                "common_dir": common_dir,
                "baseline_head": snapshot.head,
                "baseline_branch": "main",
            }
        ],
    )
    store.update_task(
        task_id,
        state="running",
        stage="commit",
        session_id="fake-unit-session",
        worker_pid=DEAD_PID,
        worker_started_at=DEAD_STARTED_AT,
    )
    store.create_attempt(task_id, "commit", "start")
    store.add_step(
        task_id, "validate", "validated", {"snapshots": [snapshot.to_dict()]}
    )
    message = tmp_path / "msg.txt"
    message.write_text("crashed commit\n\nbody\n", encoding="utf-8")
    intent = task_git.controlled_commit(
        repo,
        expected_head=snapshot.head,
        expected_candidate_tree=snapshot.candidate_tree,
        expected_changes=snapshot.changes,
        message_path=message,
        commit_label=task_id,
    )
    store.add_step(task_id, "commit", "commit_intent", intent)
    record = task_git.execute_commit(repo, intent, message)
    # crash point: the commit exists, commit_done was never recorded

    verdict = delegation.verify_task(store.get_task(task_id), store=store)
    assert verdict["action"] == "requeue"
    assert verdict["stage"] == "finalize"
    assert verdict["detail"]["recovered"] == [
        {
            "repo": str(repo),
            "parent": snapshot.head,
            "head": record["head"],
            "candidate_tree": snapshot.candidate_tree,
        }
    ]
    done = store.steps_for(task_id, kind="commit_done")
    assert len(done) == 1
    assert done[0]["detail"]["head"] == record["head"]
    assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2

    # verifying again never records the same commit twice
    delegation.verify_task(store.get_task(task_id), store=store)
    assert len(store.steps_for(task_id, kind="commit_done")) == 1
    assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2


# ---- committed but not reported ------------------------------------------------


def test_duplicate_commit_report_does_not_commit_twice(
    harness: loop.Harness, tmp_path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, commit_steps=["duplicate_report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)

    assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert final["commits"] == [
        {"repo": str(repo), "parent": baseline, "head": head}
    ]
    store = harness.store()
    assert [a["kind"] for a in store.attempts_for(task_id, "commit")] == [
        "start",
    ]
    assert len(store.steps_for(task_id, kind="commit_done")) == 1


# ---- multi-repository workspaces ----------------------------------------------


def _two_repo_project(harness: loop.Harness, tmp_path) -> tuple:
    wk = tmp_path / "wk"
    repo_a = make_repo(wk / "repoA")
    repo_b = make_repo(wk / "repoB")
    harness.add_project(
        wk,
        files=[
            {"repo": str(repo_a), "path": "src/a.py", "content": "A = 1\n"},
            {"repo": str(repo_b), "path": "src/b.py", "content": "B = 1\n"},
        ],
        changes=[
            {"repo": str(repo_a), "paths": ["src/a.py"]},
            {"repo": str(repo_b), "paths": ["src/b.py"]},
        ],
        validation=[
            {"repo": str(repo_a), "argv": [sys.executable, "-c", "print('a ok')"]},
            {"repo": str(repo_b), "argv": [sys.executable, "-c", "print('b ok')"]},
        ],
    )
    return wk, repo_a, repo_b


def test_multi_repo_workspace_commits_in_fixed_order(
    harness: loop.Harness, tmp_path
) -> None:
    _, repo_a, repo_b = _two_repo_project(harness, tmp_path)
    base_a = git("rev-parse", "HEAD", cwd=repo_a)
    base_b = git("rev-parse", "HEAD", cwd=repo_b)

    task_id = harness.submit(tmp_path / "wk")["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)

    head_a = git("rev-parse", "HEAD", cwd=repo_a)
    head_b = git("rev-parse", "HEAD", cwd=repo_b)
    assert final["commits"] == [
        {"repo": str(repo_a), "parent": base_a, "head": head_a},
        {"repo": str(repo_b), "parent": base_b, "head": head_b},
    ]
    assert git("status", "--porcelain", cwd=repo_a) == ""
    assert git("status", "--porcelain", cwd=repo_b) == ""
    assert [v["status"] for v in final["validation"]] == ["passed"]


def test_multi_repo_partial_commit_failure_resumes_remaining_repo(
    harness: loop.Harness, tmp_path
) -> None:
    _, repo_a, repo_b = _two_repo_project(harness, tmp_path)
    base_a = git("rev-parse", "HEAD", cwd=repo_a)
    base_b = git("rev-parse", "HEAD", cwd=repo_b)
    hook = repo_b / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    task_id = harness.submit(tmp_path / "wk")["task_id"]
    final = harness.wait_for(task_id, "failed", timeout_s=120)
    assert final["error"]["code"] == "agent_failed"
    # repo A kept its successful commit; repo B has none
    head_a = git("rev-parse", "HEAD", cwd=repo_a)
    assert head_a != base_a
    assert git("rev-parse", "HEAD", cwd=repo_b) == base_b
    store = harness.store()
    assert [s["detail"]["repo"] for s in store.steps_for(task_id, kind="commit_done")] == [
        str(repo_a)
    ]

    # fix the hook and resume: only repo B is committed now; repo A is not
    # committed a second time
    hook.unlink()
    services.resume_delegation(task_id)
    final = harness.wait_for(task_id, "completed", timeout_s=150)
    assert git("rev-parse", "HEAD", cwd=repo_a) == head_a
    head_b = git("rev-parse", "HEAD", cwd=repo_b)
    assert head_b != base_b
    assert final["commits"] == [
        {"repo": str(repo_a), "parent": base_a, "head": head_a},
        {"repo": str(repo_b), "parent": base_b, "head": head_b},
    ]


# ---- overlapping repositories across projects ----------------------------------


def test_overlapping_repo_projects_run_serialized(harness: loop.Harness, tmp_path) -> None:
    parent = tmp_path / "ov"
    repo = make_repo(parent / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    # project one is the repository itself; project two is the parent
    # directory whose frozen repo set resolves to the same git common dir.
    # Task one runs a slow implement round so the overlap window is observable.
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 8
    harness._write_config()
    harness.add_project(
        parent,
        files=[{"repo": str(repo), "path": "src/feature2.py", "content": "VALUE = 2\n"}],
        changes=[{"repo": str(repo), "paths": ["src/feature2.py"]}],
        validation=[{"repo": str(repo), "argv": [sys.executable, "-c", "print('two ok')"]}],
    )
    task_one = harness.submit(repo, plan="plan one")["task_id"]
    harness.wait_for(task_one, "running", stage="implement")
    task_two = harness.submit(parent, plan="plan two")["task_id"]
    assert harness.show(task_two)["project"] == str(parent.resolve())

    store = harness.store()
    samples = 0
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        one = store.get_task(task_one)
        two = store.get_task(task_two)
        if one["state"] == "completed":
            break
        assert two["state"] == "queued", (
            f"task two was {two['state']!r} while task one still holds the repository"
        )
        samples += 1
        time.sleep(0.25)
    assert samples > 10

    final_two = harness.wait_for(task_two, "completed", timeout_s=150)
    head_one = harness.show(task_one)["commits"][0]["head"]
    assert harness.show(task_one)["commits"][0]["parent"] == baseline
    # the second project wrote on top of the first one's commit, never beside it
    assert final_two["commits"][0]["parent"] == head_one
    assert final_two["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)


# ---- agent_processes_alive soft-block auto-recovery (issue #6) ----------------


def test_agent_processes_alive_after_commit_auto_recovers(
    harness: loop.Harness, tmp_path
) -> None:
    """Committed report + lingering process group stays blocked while alive;
    after the group exits the daemon requeues into finalize without resume.
    """
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, commit_steps=["child_alive"])
    task_id = harness.submit(repo)["task_id"]
    try:
        blocked = harness.wait_for(task_id, "blocked", timeout_s=120)
        assert blocked["error"]["code"] == "agent_processes_alive"
        store = harness.store()
        assert store.latest_report(task_id, "committed") is not None
        head_while_blocked = git("rev-parse", "HEAD", cwd=repo)
        assert head_while_blocked != baseline
        # Must not complete while the process group is still alive.
        time.sleep(3)
        still = harness.show(task_id)
        assert still["state"] == "blocked"
        assert still["error"]["code"] == "agent_processes_alive"
        # Group exits → daemon auto-recovers; no manual resume.
        loop.stop_agent_groups(harness, task_id)
        final = harness.wait_for(task_id, "completed", timeout_s=120)
        assert final["error"] is None
        assert final["commits"][0]["parent"] == baseline
        assert final["commits"][0]["head"] == head_while_blocked
        assert len(git("log", "--oneline", cwd=repo).splitlines()) == 2
        assert [a["kind"] for a in store.attempts_for(task_id, "commit")] == ["start"]
    finally:
        loop.stop_agent_groups(harness, task_id)


def test_verify_task_holds_on_blocked_pgid(snow_config) -> None:
    """Persisted pgid keeps agent_processes_alive blocked until the group dies."""
    store = TaskStore()
    store.init()
    child = pp.spawn_managed(
        [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    try:
        task_id = _queued_task(store, "/pgid-hold")
        store.update_task(
            task_id,
            state="blocked",
            stage="commit",
            blocked_reason="agent_processes_alive",
            blocked_detail=json.dumps({"pgid": child.pid}),
            session_id="fake-session",
        )
        # Seed a committed report so recovery would otherwise advance to finalize.
        attempt = store.create_attempt(task_id, "commit", "start")
        store.finish_attempt(attempt["attempt_id"], "done")
        store.create_task_layout(task_id)
        evidence = store.task_dir(task_id) / "committed.json"
        body = '{"schema_version":1,"commit_message":"x"}'
        evidence.write_text(body, encoding="utf-8")
        store.record_report(
            task_id=task_id,
            attempt_id=attempt["attempt_id"],
            stage="committed",
            evidence_sha256=sha256_hex(body.encode("utf-8")),
            evidence_path=str(evidence),
        )
        hold = delegation.verify_task(store.get_task(task_id), store=store)
        assert hold["action"] == "blocked"
        assert hold["reason"] == "agent_process_alive"
        pp.signal_group(child, pp.STOP_KILL)
        child.wait(timeout=5)
        free = delegation.verify_task(store.get_task(task_id), store=store)
        assert free["action"] == "requeue"
        assert free["stage"] == "finalize"
    finally:
        if child.poll() is None:
            pp.signal_group(child, pp.STOP_KILL)
            child.wait(timeout=5)


def _dirty_nested_checkout(tmp_path):
    """Parent repo plus a non-ignored nested repo with one tracked modification.

    The nested checkout is not a submodule and is not gitignored, so it is its
    own delivery repo. Parent status lists that untracked directory; Snow does
    not treat it as parent content.
    """
    parent = make_repo(tmp_path / "workspace")
    nested = make_repo(parent / "nested-lib")
    (nested / "src").mkdir()
    config = nested / "src" / "config.py"
    config.write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "-A", cwd=nested)
    git("commit", "-q", "-m", "config", cwd=nested)
    config.write_text("VALUE = 2\n", encoding="utf-8")
    return parent, nested, config


def _block_on_dirty_worktree(store: TaskStore, project) -> str:
    task_id = _queued_task(store, str(project.resolve()))
    store.update_task(
        task_id,
        state="blocked",
        stage="preflight",
        blocked_reason="worktree_not_clean",
        blocked_detail=json.dumps({"message": "nested worktree is dirty"}),
    )
    return task_id


def test_worktree_not_clean_stays_blocked_until_clean_then_resume_and_daemon(
    snow_config, tmp_path
) -> None:
    """Dirty nested worktree is not terminal, and Snow does not edit the file.

    While dirty, verify and resume refuse. The daemon leaves the task blocked.
    Once the user restores the file, the daemon requeues preflight. A cancel
    request on the blocked task is finished by the daemon's stop flow, and the
    cancelled task is never resumed afterwards.
    """
    parent, nested, config = _dirty_nested_checkout(tmp_path)
    store = TaskStore()
    store.init()
    task_id = _block_on_dirty_worktree(store, parent)

    held = delegation.verify_task(store.get_task(task_id), store=store)
    assert held["action"] == "blocked"
    assert held["reason"] == "worktree_not_clean"
    dirty_repos = [item["repo"] for item in held["detail"]["repos"]]
    assert any(repo.endswith("nested-lib") for repo in dirty_repos)
    with pytest.raises(SnowError) as err:
        delegation.resume_task(task_id, store=store)
    assert err.value.code == "resume_not_ready"
    assert config.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert git("status", "--porcelain", cwd=nested) != ""
    assert store.get_task(task_id)["state"] == "blocked"

    task_daemon._recover_dead_workers(store)
    assert store.get_task(task_id)["state"] == "blocked"
    assert config.read_text(encoding="utf-8") == "VALUE = 2\n"

    # An explicit cancel is finished by the recovery loop once the worktrees
    # are clean; the cancelled task no longer has a resume exception.
    store.update_task(task_id, cancel_requested=1)
    git("checkout", "--", "src/config.py", cwd=nested)
    assert git("status", "--porcelain", cwd=nested) == ""
    assert git("status", "--porcelain", cwd=parent).strip() in {
        "?? nested-lib/", "?? nested-lib",
    }
    task_daemon._recover_dead_workers(store)
    assert store.get_task(task_id)["state"] == "cancelled"
    assert store.get_task(task_id)["cancel_requested"] is False
    with pytest.raises(SnowError) as err:
        delegation.resume_task(task_id, store=store)
    assert err.value.code == "invalid_task_state"
    assert config.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_dirty_nested_worktree_committed_by_agent_in_preflight(
    harness: loop.Harness, tmp_path
) -> None:
    """Preflight delegates a pending-commit round so dirty worktrees do not block."""
    parent, nested, config = _dirty_nested_checkout(tmp_path)
    nested_baseline = git("rev-parse", "HEAD", cwd=nested)
    harness.add_project(
        parent,
        files=[],
        changes=[],
        no_change=True,
        validation=[
            {"repo": str(parent), "argv": [sys.executable, "-c", "print('ok')"]}
        ],
    )
    task_id = harness.submit(parent)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert len(final["preflight_commits"]) == 1
    assert final["preflight_commits"][0]["repo"] == str(nested)
    assert final["preflight_commits"][0]["parent"] == nested_baseline
    assert final["preflight_commits"][0]["head"] == git("rev-parse", "HEAD", cwd=nested)
    assert config.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert git("status", "--porcelain", cwd=parent).strip() in {
        "?? nested-lib/", "?? nested-lib",
    }
    assert git("status", "--porcelain", cwd=nested) == ""


def test_preflight_pending_commit_mismatch_fails_when_agent_tampers(
    harness: loop.Harness, tmp_path
) -> None:
    """Preflight pauses with pending_commit_mismatch if the agent alters the dirty tree.

    A tampered pending-commit round cannot be solved by re-running it, so the
    deterministic error parks the task in the failed state immediately (no retry budget).
    """
    parent, _nested, _config = _dirty_nested_checkout(tmp_path)
    harness.add_project(
        parent,
        preflight_steps=["tamper"],
        files=[],
        changes=[],
        no_change=True,
        validation=[
            {"repo": str(parent), "argv": [sys.executable, "-c", "print('ok')"]}
        ],
    )
    task_id = harness.submit(parent)["task_id"]
    failed = harness.wait_for(task_id, "failed", timeout_s=60)
    assert failed["error"]["code"] == "pending_commit_mismatch"
    assert failed["retry"]["attempts_used"] == 0  # deterministic: no retries spent


def test_dirty_nested_worktree_fails_after_budget_and_resumes(
    harness: loop.Harness, tmp_path
) -> None:
    """Uncommitted preflight changes burn the retry budget, then park in the failed state.

    Once failed, cleaning the worktree does not auto-restart the task; only a
    user resume continues it.
    """
    parent, nested, config = _dirty_nested_checkout(tmp_path)
    harness.add_project(
        parent,
        preflight_steps=["noop"] * 6,  # never commits across all three attempts
        files=[],
        changes=[],
        no_change=True,
        validation=[
            {"repo": str(parent), "argv": [sys.executable, "-c", "print('ok')"]}
        ],
    )
    task_id = harness.submit(parent)["task_id"]
    failed = harness.wait_for(task_id, "failed", timeout_s=120)
    assert failed["state"] == "failed"
    assert failed["error"]["code"] == "worktree_not_clean"
    assert failed["retry"]["attempts_used"] == 3
    assert config.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert git("status", "--porcelain", cwd=nested) != ""

    # the user cleans the worktree: the failed task stays failed (no auto restart)
    git("checkout", "--", "src/config.py", cwd=nested)
    time.sleep(3)
    still = harness.show(task_id)
    assert still["state"] == "failed"

    services.resume_delegation(task_id)
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert final["commits"]
    assert all(item.get("no_change") for item in final["commits"])
    assert config.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert git("status", "--porcelain", cwd=parent).strip() in {
        "?? nested-lib/", "?? nested-lib",
    }
    assert git("status", "--porcelain", cwd=nested) == ""


def test_dirty_nested_worktree_resume_continues_when_daemon_is_stopped(
    harness: loop.Harness, tmp_path
) -> None:
    """Resume of a failed task is a real continuation, daemon or not."""
    parent, nested, config = _dirty_nested_checkout(tmp_path)
    harness.add_project(
        parent,
        preflight_steps=["noop"] * 6,
        files=[],
        changes=[],
        no_change=True,
        validation=[
            {"repo": str(parent), "argv": [sys.executable, "-c", "print('ok')"]}
        ],
    )
    task_id = harness.submit(parent)["task_id"]
    failed = harness.wait_for(task_id, "failed", timeout_s=120)
    assert failed["error"]["code"] == "worktree_not_clean"
    harness.stop_daemon()

    with pytest.raises(SnowError) as err:
        services.resume_delegation(task_id)
    assert err.value.code == "resume_not_ready"
    assert config.read_text(encoding="utf-8") == "VALUE = 2\n"

    git("checkout", "--", "src/config.py", cwd=nested)
    resumed = services.resume_delegation(task_id)
    assert resumed["state"] == "queued"
    assert resumed["stage"] == "preflight"
    store = harness.store()
    assert store.get_task(task_id)["state"] == "queued"  # waits for the daemon
    harness.start_daemon()
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert all(item.get("no_change") for item in final["commits"])
    assert config.read_text(encoding="utf-8") == "VALUE = 1\n"


# ---- late (迟报) reports ---------------------------------------------------------


def test_late_report_within_grace_is_accepted(harness: loop.Harness, tmp_path) -> None:
    import _agent_matrix as matrix

    matrix.late_report_within_grace_is_accepted(harness, tmp_path)


def test_late_report_after_grace_is_rejected_stale(
    harness: loop.Harness, tmp_path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["late_report", "slow_report"])
    # Daemon enforces a 5s per-task respawn guard; fire the late reporter after
    # round 2 has opened the IPC socket (t~5.2s..11.2s) so it hits stale_attempt.
    harness.config["projects"][str(repo)]["implement"]["late_report_s"] = 6.5
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 6.0
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]

    final = harness.wait_for(task_id, "completed", timeout_s=150)
    assert final["commits"]

    store = harness.store()
    attempts = store.attempts_for(task_id, "implement")
    assert [a["kind"] for a in attempts] == ["start", "missing_report"]
    # the first round never got a report; the second one did
    assert store.report_for(task_id, attempts[0]["attempt_id"], "implemented") is None
    assert store.report_for(task_id, attempts[1]["attempt_id"], "implemented") is not None

    # the detached late reporter's outcome: the report CLI must have been
    # rejected as stale against the finished attempt
    result_path = store.task_dir(task_id) / "late-report-result.txt"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not result_path.exists():
        time.sleep(0.5)
    assert result_path.exists(), "the late reporter never recorded its outcome"
    content = result_path.read_text(encoding="utf-8")
    assert content.splitlines()[0] == "1"
    assert "stale_attempt" in content


# ---- daemon restart does not touch a running worker -----------------------------


def test_daemon_restart_keeps_worker_running(harness: loop.Harness, tmp_path) -> None:
    """Stopping the daemon never touches a worker mid-round.

    The round stays open past the daemon stop and the worker drives the whole
    remaining flow (report acceptance, commit round, finalize) without any
    daemon. A failed round instead parks as a queued backoff retry that only
    the daemon revives - restarting it continues the task exactly once.
    """
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    # round one stays open long enough to observe the daemon stop inside it
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 3
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    task = wait_for_session(store, task_id)
    worker_pid = task["worker_pid"]

    assert services.daemon_stop()["stopped"] is True
    assert services.daemon_status()["running"] is False
    time.sleep(1.0)
    task = store.get_task(task_id)
    assert task["state"] == "running"
    assert task["worker_pid"] == worker_pid
    assert process_alive(worker_pid, task["worker_started_at"]) is True

    # the worker keeps driving the whole flow without any daemon
    final = harness.wait_for(task_id, "completed", timeout_s=150)
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == ["start"]

    # restarting the daemon must not re-run or re-spawn the finished task
    attempts_before = store.attempts_for(task_id)
    worker_before = store.get_task(task_id)
    harness.start_daemon()
    time.sleep(1.5)
    assert store.get_task(task_id)["state"] == "completed"
    assert store.get_task(task_id)["worker_pid"] == worker_before["worker_pid"]
    assert store.attempts_for(task_id) == attempts_before
    status = services.daemon_status()
    assert status["running"] is True
    assert status["tasks"]["running"] == 0


def test_backoff_retry_waits_for_daemon_restart(harness: loop.Harness, tmp_path) -> None:
    """A failed round requeues with a database delay; only the daemon retries it.

    While the daemon is stopped the task stays queued with its budget and
    schedule persisted; restarting the daemon continues it within the budget.
    """
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail", "report"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        task = store.get_task(task_id)
        if task["state"] == "queued" and task["attempt_count"] == 1:
            break
        time.sleep(0.05)
    assert task["state"] == "queued"
    assert task["attempt_count"] == 1  # the failure survived, counted exactly once
    assert task["not_before"]

    harness.stop_daemon()
    time.sleep(1.5)
    still = store.get_task(task_id)
    assert still["state"] == "queued"  # no daemon: the backoff retry waits
    assert still["attempt_count"] == 1

    harness.start_daemon()
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["commits"]
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == [
        "start", "missing_report",
    ]


def test_worker_crash_after_accepted_report_observes_existing_round(harness, tmp_path):
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["report_then_pause"])
    task_id = harness.submit(repo)["task_id"]
    store = harness.store()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if store.latest_report(task_id, "implemented") is not None:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("Implementation was never reported")
    task = store.get_task(task_id)
    old_pid = task["worker_pid"]
    kill_worker(task)
    wait_worker_replaced(harness, task_id, old_pid)
    assert store.get_task(task_id)["stage"] == "implement"
    assert not store.attempts_for(task_id, "commit")
    final = harness.wait_for(task_id, "completed", timeout_s=60)
    assert final["commits"]
    assert len(store.attempts_for(task_id, "implement")) == 1


def test_deterministic_preflight_failure_fails_and_cancels_without_discovery(
    harness: loop.Harness, tmp_path
) -> None:
    """A project that is not a git work tree parks the task, then cancels.

    The deterministic discovery failure never retries; pausing and cancelling
    work without any live worker, even though project discovery itself fails.
    """
    project = tmp_path / "not-a-repo"
    project.mkdir()
    submitted = harness.submit(project)  # daemon is running; the store accepts it
    task_id = submitted["task_id"]
    final = harness.wait_for(task_id, "failed")
    assert final["error"]["code"] == "project_not_git"
    paused = services.pause_delegation(task_id)
    assert paused["state"] == "paused"
    result = services.cancel_delegation(task_id)
    assert result["cancelled_now"] is True
    assert harness.show(task_id)["state"] == "cancelled"
    with pytest.raises(SnowError) as err:
        services.resume_delegation(task_id)
    assert err.value.code == "invalid_task_state"
