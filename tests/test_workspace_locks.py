"""Workspace locks and cross-config-directory occupancy at unit and CLI level.

Repository and project lock files live with the workspace, so two snow-agent
configuration directories contend on one file. These tests hold locks in
process and drive the real store, task views and CLI text; the two-daemon
serialization itself runs end to end in test_delegation_loop.py.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import delegation, services, task_git, task_locks
from snow_agent.core.platform_locks import lock_fd
from snow_agent.core.task_store import TaskStore
from snow_agent.runtime.worker import Worker, _Locks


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
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    return path


def _config_dir(tmp_path: Path, name: str) -> Path:
    directory = tmp_path / name
    directory.mkdir()
    return directory


def _foreign_holder(config_dir: Path, task_id: str | None = "t-holder") -> dict:
    """What a lock file names when a task of ``config_dir`` holds it."""
    return {"config_dir": str(config_dir), "daemon_pid": 4242, "task_id": task_id}


def _recorded_holder(config_dir: Path, task_id: str) -> dict:
    """The same identity as this process writes it: no daemon is involved."""
    return {"config_dir": str(config_dir), "daemon_pid": None, "task_id": task_id}


def _seed_task(store: TaskStore, repo: Path, key: str) -> str:
    task = store.create_task(
        project_key=str(repo),
        agent="codex",
        workflow="coding",
        input_path=str(repo.parent / f"{key}.md"),
        input_sha256="a" * 64,
        idempotency_key=key,
        fingerprint=key,
    )
    return task["task_id"]


# ---- lock placement --------------------------------------------------------------


def test_repo_lock_follows_the_workspace_across_config_dirs(tmp_path: Path) -> None:
    """Two config directories contend on one lock file inside the git dir."""
    repo = make_repo(tmp_path / "repo")
    common_dir = str(task_git.repo_identity(repo)[1])
    store_a = TaskStore(_config_dir(tmp_path, "cfg-a"))
    store_b = TaskStore(_config_dir(tmp_path, "cfg-b"))

    locks_a = _Locks(store_a, "t-1")
    assert locks_a.acquire("repo", common_dir)
    lock_dir = repo / ".git" / "snow-agent" / "locks"
    assert (lock_dir / f"repo-{task_locks._digest(common_dir)}.lock").exists()
    assert git("status", "--porcelain", cwd=repo) == ""  # invisible to git

    locks_b = _Locks(store_b, "t-2")
    assert not locks_b.acquire("repo", common_dir)
    assert locks_b.contention["holder"] == {
        "config_dir": str(store_a.base_dir),
        "daemon_pid": None,
        "task_id": "t-1",
    }
    expected = lock_dir / f"repo-{task_locks._digest(common_dir)}.lock"
    assert locks_b.contention["path"] == str(expected)

    locks_a.release()
    assert locks_b.acquire("repo", common_dir)
    locks_b.release()


def test_repo_lock_shared_by_worktrees_across_config_dirs(tmp_path: Path) -> None:
    """A linked worktree task and the main worktree task serialize for real."""
    main = make_repo(tmp_path / "main")
    linked = tmp_path / "linked"
    git("worktree", "add", str(linked), cwd=main)
    common_dir = str(task_git.repo_identity(main)[1])
    locks_a = _Locks(TaskStore(_config_dir(tmp_path, "cfg-a")), "t-main")
    locks_b = _Locks(TaskStore(_config_dir(tmp_path, "cfg-b")), "t-linked")
    assert locks_a.acquire("repo", task_git.repo_identity(linked)[1])
    assert not locks_b.acquire("repo", common_dir)
    locks_a.release()
    assert locks_b.acquire("repo", common_dir)
    locks_b.release()


def test_proj_lock_outside_git_uses_machine_fallback(
    tmp_path: Path, machine_locks_dir: Path
) -> None:
    """Non-git projects fall back to the machine-level lock location."""
    plain = tmp_path / "plain"
    plain.mkdir()
    locks_a = _Locks(TaskStore(_config_dir(tmp_path, "cfg-a")), "t-1")
    locks_b = _Locks(TaskStore(_config_dir(tmp_path, "cfg-b")), "t-2")
    assert locks_a.acquire("proj", str(plain))
    lock_files = list(machine_locks_dir.glob("proj-*.lock"))
    assert [path.name for path in lock_files] == [
        f"proj-{task_locks._digest(str(plain))}.lock"
    ]
    assert not locks_b.acquire("proj", str(plain))
    assert locks_b.contention["path"] == str(lock_files[0])
    assert locks_b.contention["holder"]["config_dir"] == str(tmp_path / "cfg-a")
    locks_a.release()
    assert locks_b.acquire("proj", str(plain))
    locks_b.release()


def test_unwritable_git_dir_falls_back_to_machine_lock(
    tmp_path: Path, machine_locks_dir: Path, monkeypatch
) -> None:
    """A repository whose git dir cannot be written still gets a shared lock."""
    repo = make_repo(tmp_path / "repo")
    common_dir = repo / ".git"
    original_mode = common_dir.stat().st_mode & 0o777
    if os.name == "nt" or os.geteuid() == 0:
        (common_dir / task_locks.GIT_LOCK_PARENT).write_bytes(b"blocked")
    else:
        common_dir.chmod(0o500)
    try:
        locks_a = _Locks(TaskStore(_config_dir(tmp_path, "cfg-a")), "t-1")
        assert locks_a.acquire("repo", str(common_dir))
        fallback = machine_locks_dir / f"repo-{task_locks._digest(str(common_dir))}.lock"
        assert fallback.exists()
        locks_b = _Locks(TaskStore(_config_dir(tmp_path, "cfg-b")), "t-2")
        assert not locks_b.acquire("repo", str(common_dir))
        assert locks_b.contention["path"] == str(fallback)
        locks_a.release()
    finally:
        common_dir.chmod(original_mode)


def test_no_usable_workspace_lock_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy config-directory file alone never passes for the lock.

    With both the git dir and the machine-level location unusable, a worker
    must not start on the strength of a file other config directories never
    see; it fails as it always did when its lock location was unwritable.
    """
    repo = make_repo(tmp_path / "repo")
    common_dir = repo / ".git"
    original_mode = common_dir.stat().st_mode & 0o777
    if os.name == "nt" or os.geteuid() == 0:
        (common_dir / task_locks.GIT_LOCK_PARENT).write_bytes(b"blocked")
    else:
        common_dir.chmod(0o500)
    not_a_directory = tmp_path / "machine-locks-is-a-file"
    not_a_directory.write_text("", encoding="utf-8")
    monkeypatch.setenv("SNOW_AGENT_MACHINE_LOCK_DIR", str(not_a_directory))
    store = TaskStore(_config_dir(tmp_path, "cfg"))
    store.init()
    legacy = task_locks.legacy_lock_path("repo", str(common_dir), store.locks_dir)
    try:
        with pytest.raises(OSError):
            _Locks(store, "t-1").acquire("repo", str(common_dir))
        assert not legacy.exists()  # the free legacy file was not taken
    finally:
        common_dir.chmod(original_mode)


def test_legacy_config_dir_lock_still_excludes_newer_code(tmp_path: Path) -> None:
    """A same-directory release without workspace locks keeps its file respected."""
    repo = make_repo(tmp_path / "repo")
    store = TaskStore(_config_dir(tmp_path, "cfg"))
    store.init()
    task_id = _seed_task(store, repo, "k-legacy")
    key = str(repo)
    legacy = task_locks.legacy_lock_path("proj", key, store.locks_dir)
    # What such a release leaves behind: a held file that names no holder.
    old_fd = os.open(legacy, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert lock_fd(old_fd, blocking=False)
        locks = _Locks(store, "t-new")
        assert not locks.acquire("proj", key)
        assert locks.contention["path"] == str(legacy)
        assert locks.contention["holder"] is None
        locks.release()
        worker = Worker(store, task_id)
        assert not worker._prepare_locks(store.get_task(task_id))
    finally:
        os.close(old_fd)
    # Without a named foreign holder nothing is recorded as an occupancy.
    assert store.get_task(task_id)["blocked_reason"] is None
    successor = Worker(store, task_id)
    assert successor._prepare_locks(store.get_task(task_id))
    successor.locks.release()


# ---- recording and showing the foreign holder -------------------------------------


def test_worker_records_the_foreign_holder_of_the_workspace(
    tmp_path: Path,
) -> None:
    """A losing worker keeps its queued task and records who holds the workspace."""
    repo = make_repo(tmp_path / "repo")
    store_a = TaskStore(_config_dir(tmp_path, "cfg-a"))
    store_b = TaskStore(_config_dir(tmp_path, "cfg-b"))
    store_a.init()
    store_b.init()
    task_id = _seed_task(store_b, repo, "k-occ")
    locks_a = _Locks(store_a, "t-holder")
    assert locks_a.acquire("proj", str(repo))
    assert locks_a.acquire("repo", str(task_git.repo_identity(repo)[1]))

    worker = Worker(store_b, task_id)
    assert not worker._prepare_locks(store_b.get_task(task_id))
    current = store_b.get_task(task_id)
    assert current["state"] == "queued"
    assert current["blocked_reason"] == task_locks.WORKSPACE_OCCUPIED_REASON
    record = json.loads(current["blocked_detail"])
    assert record.pop("recorded_at")  # only the identity is compared below
    assert record["holder"] == _recorded_holder(store_a.base_dir, "t-holder")
    assert record["workspace"] == str(repo)
    assert record["lock_path"] == str(
        task_locks.primary_lock_path("proj", str(repo))
    )

    def _identity() -> dict:
        payload = json.loads(store_b.get_task(task_id)["blocked_detail"])
        payload.pop("recorded_at")  # only the identity is asserted
        return payload

    # A later attempt against the same holder refreshes the record in place.
    assert not Worker(store_b, task_id)._prepare_locks(store_b.get_task(task_id))
    assert _identity() == record

    # A holder of this config directory is the local queue's business.
    locks_a.release()
    locks_own = _Locks(store_b, "t-sibling")
    assert locks_own.acquire("proj", str(repo))
    assert not Worker(store_b, task_id)._prepare_locks(store_b.get_task(task_id))
    assert _identity() == record
    locks_own.release()

    # The next foreign holder replaces the recorded identity.
    assert _Locks(store_a, "t-holder2").acquire("proj", str(repo))
    assert not Worker(store_b, task_id)._prepare_locks(store_b.get_task(task_id))
    assert _identity()["holder"] == _recorded_holder(store_a.base_dir, "t-holder2")


def test_claim_clears_the_workspace_occupancy_record(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    task_id = _seed_task(store, tmp_path / "proj", "k-clear")
    store.update_task(
        task_id,
        blocked_reason=task_locks.WORKSPACE_OCCUPIED_REASON,
        blocked_detail=json.dumps({"workspace": str(tmp_path / "proj"), "lock_path": "/x.lock"}),
    )
    assert store.claim_task(task_id, 1234, "2026-01-01T00:00:00+00:00")
    claimed = store.get_task(task_id)
    assert claimed["state"] == "running"
    assert claimed["blocked_reason"] is None
    assert claimed["blocked_detail"] is None


def test_wait_note_lands_only_on_tasks_snow_still_schedules(
    snow_config: Path, tmp_path: Path
) -> None:
    """A task paused or cancelled during a failed attempt keeps its own state."""
    store = TaskStore()
    store.init()
    note = {"workspace": str(tmp_path / "proj"), "lock_path": "/x.lock"}

    def _seed(key: str) -> str:
        # One project per task: the project FIFO must not block the claims below.
        return _seed_task(store, tmp_path / "projects" / key, key)

    queued = _seed("k-note-queued")
    running = _seed("k-note-running")
    assert store.claim_task(running, 1234, "2026-01-01T00:00:00+00:00")
    paused = _seed("k-note-paused")
    assert store.transition_queued_task(paused, "paused")
    cancelled = _seed("k-note-cancelled")
    assert store.transition_queued_task(cancelled, "cancelled")
    for task_id in (queued, running):
        assert store.note_waiting(task_id, task_locks.WORKSPACE_OCCUPIED_REASON, note)
    # The user's pause or cancel landed between the failed attempt and the note.
    for task_id in (paused, cancelled):
        assert not store.note_waiting(task_id, task_locks.WORKSPACE_OCCUPIED_REASON, note)
        task = store.get_task(task_id)
        assert task["blocked_reason"] is None and task["blocked_detail"] is None
    for task_id in (queued, running):
        assert json.loads(store.get_task(task_id)["blocked_detail"]) == note


def test_task_views_name_the_live_holder(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """workspace_occupied tracks the lock as it is now, in views and CLI text."""
    repo = make_repo(tmp_path / "repo")
    other = _config_dir(tmp_path, "cfg-other")
    store = TaskStore()
    store.init()
    task_id = _seed_task(store, repo, "k-live")
    lock_path = task_locks.primary_lock_path("proj", str(repo))
    store.update_task(
        task_id,
        blocked_reason=task_locks.WORKSPACE_OCCUPIED_REASON,
        blocked_detail=json.dumps(
            {
                "workspace": str(repo),
                "lock_path": str(lock_path),
                "holder": _foreign_holder(other, "t-stale"),
                "recorded_at": "2026-01-01T00:00:00+00:00",
            }
        ),
    )

    def _show() -> dict:
        return delegation.show_task(task_id)

    # Nothing holds the lock: the stored record claims nothing.
    assert _show()["workspace_occupied"] is None
    assert _show()["error"] is None
    assert _show()["next_steps"] == ["The task is waiting for a worker; poll it again later."]

    held, _contention = task_locks.acquire_lock(
        "proj", str(repo), _foreign_holder(other, "t-live"), legacy_dir=store.locks_dir
    )
    try:
        full = _show()
        assert full["state"] == "queued"
        assert full["workspace_occupied"] == {
            "workspace": str(repo),
            "lock_path": str(lock_path),
            "holder": _foreign_holder(other, "t-live"),
        }
        # A wait is not a failure: the queued task carries no error.
        assert full["error"] is None
        assert full["next_steps"] == [
            delegation.workspace_occupied_hint(full["workspace_occupied"])
        ]

        assert run_cli(["task", "show", task_id]) == 0
        show_text = capsys.readouterr().out
        assert f"workspace_occupied: {repo}" in show_text
        assert f"held by another snow-agent config directory: {other}" in show_text
        assert "(daemon pid 4242, task t-live)" in show_text
        assert "error:" not in show_text

        assert run_cli(["task", "list", "--json"]) == 0
        rows = json.loads(capsys.readouterr().out)["tasks"]
        assert rows[0]["workspace_occupied"]["holder"]["task_id"] == "t-live"
        assert run_cli(["task", "list"]) == 0
        list_text = capsys.readouterr().out
        assert f"waiting for {other} (daemon pid 4242, task t-live)" in list_text

        assert run_cli(["daemon", "status"]) == 0
        status_text = capsys.readouterr().out
        assert "workspaces held by another snow-agent config directory:" in status_text
        assert f"held by {other} (daemon pid 4242, task t-live)" in status_text
        assert "they are not lost." in status_text
        assert run_cli(["daemon", "status", "--json"]) == 0
        occupied = json.loads(capsys.readouterr().out)["occupied"]
        assert occupied == [
            {
                "workspace": str(repo),
                "holder": _foreign_holder(other, "t-live"),
                "task_ids": [task_id],
            }
        ]
    finally:
        task_locks.release_fds(held)

    # Released: the record is still stored, but nothing is reported as held.
    assert store.get_task(task_id)["blocked_reason"] == task_locks.WORKSPACE_OCCUPIED_REASON
    assert _show()["workspace_occupied"] is None
    assert run_cli(["daemon", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["occupied"] == []


def test_occupied_workspaces_reports_only_foreign_holders(
    snow_config: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    other = _config_dir(tmp_path, "cfg-other")
    store = TaskStore()
    store.init()
    task_id = _seed_task(store, repo, "k-occ-view")
    common_dir = str(task_git.repo_identity(repo)[1])
    store.freeze_repos(
        task_id,
        [
            {
                "repo_path": str(repo),
                "git_dir": task_git.repo_identity(repo)[0],
                "common_dir": common_dir,
                "baseline_head": git("rev-parse", "HEAD", cwd=repo),
                "baseline_branch": "main",
            }
        ],
    )

    def _hold(config_dir: Path) -> list[int]:
        taken, _contention = task_locks.acquire_lock(
            "repo", common_dir, _foreign_holder(config_dir, None)
        )
        assert taken
        return taken

    held = _hold(other)
    assert task_locks.occupied_workspaces(store) == [
        {
            "workspace": str(repo),
            "holder": _foreign_holder(other, None),
            "task_ids": [task_id],
        }
    ]
    task_locks.release_fds(held)

    own = _hold(store.base_dir)
    assert task_locks.occupied_workspaces(store) == []
    task_locks.release_fds(own)


# ---- delegate submit ------------------------------------------------------------------


def test_submit_names_the_foreign_holder(snow_config: Path, tmp_path: Path) -> None:
    """Every submission answer names the occupant instead of a silent queue."""
    repo = make_repo(tmp_path / "repo")
    other = _config_dir(tmp_path, "cfg-other")

    def _submit(key: str, workflow: str | None = None) -> dict:
        return delegation.submit_task(
            cwd=str(repo),
            agent="codex",
            input_text="implement the plan",
            idempotency_key=key,
            workflow=workflow,
        )

    held, _contention = task_locks.acquire_lock("proj", str(repo), _foreign_holder(other))
    try:
        expected = {
            "workspace": str(repo),
            "lock_path": str(task_locks.primary_lock_path("proj", str(repo))),
            "holder": _foreign_holder(other),
        }
        first = _submit("k-occ-submit")
        assert first["state"] == "queued"
        assert first["workspace_occupied"] == expected
        assert first["next_steps"][-1] == delegation.workspace_occupied_hint(expected)

        # A retry of the same request (lost response, same idempotency key).
        again = _submit("k-occ-submit")
        assert again["task_id"] == first["task_id"]
        assert again["workspace_occupied"] == expected

        # free delegation locks by project only and meets the same holder.
        free_flow = _submit("k-occ-free", workflow="free")
        assert free_flow["workflow"] == "free"
        assert free_flow["workspace_occupied"] == expected
    finally:
        task_locks.release_fds(held)

    settled = _submit("k-settled-submit")
    assert settled["workspace_occupied"] is None
    assert not any("configuration directory" in step for step in settled["next_steps"])


def test_delegate_submit_text_names_the_foreign_holder(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch
) -> None:
    """The text result states the occupant in one readable line."""
    other = _config_dir(tmp_path, "cfg-other")
    occupied = {
        "workspace": str(tmp_path / "repo"),
        "lock_path": str(tmp_path / "repo" / ".git" / "snow-agent" / "locks" / "proj-x.lock"),
        "holder": _foreign_holder(other),
    }
    submitted = {
        "task_id": "t-wait",
        "state": "queued",
        "queue_position": 1,
        "project": occupied["workspace"],
        "title": "wait behind the other daemon",
        "workspace_occupied": occupied,
    }
    monkeypatch.setattr(services, "submit_delegation", lambda **_kwargs: submitted)
    assert run_cli(
        ["delegate", "submit", "--cwd", occupied["workspace"], "--agent", "codex",
         "--task", "implement the plan", "--title", "wait behind the other daemon"]
    ) == 0
    text = capsys.readouterr().out
    assert (
        f"  workspace occupied: held by {other} (daemon pid 4242, task t-holder);"
        " this task waits until that task finishes."
    ) in text
