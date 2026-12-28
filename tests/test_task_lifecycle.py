"""Unit coverage for the bounded retry, stop/rollback, pagination, retention
and schema-migration contracts (no daemon; real SQLite and real git repos).

The daemon/worker-level behaviour of the same contracts lives in
``test_delegation_loop.py`` / ``test_delegation_recovery.py``; this file pins
the store- and core-level rules they rely on.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.core import delegation, task_archive, task_git, task_ipc, task_socket
from snow_agent.core import platform_ipc as ipc
from snow_agent.core.errors import SnowError
from snow_agent.core.task_store import SCHEMA_VERSION, TaskStore, sha256_hex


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


def submit(store: TaskStore, repo: Path, key: str, plan: str = "plan") -> dict:
    return delegation.submit_task(
        cwd=str(repo), agent="codex", input_text=plan, idempotency_key=key, store=store
    )


def freeze(store: TaskStore, task_id: str, repo: Path) -> None:
    store.freeze_repos(
        task_id,
        [
            {
                "repo_path": str(repo),
                "git_dir": str(repo / ".git"),
                "common_dir": str(repo / ".git"),
                "baseline_head": git("rev-parse", "HEAD", cwd=repo),
                "baseline_branch": "main",
            }
        ],
    )


# ---- retry budget ----------------------------------------------------------------


def test_record_attempt_failure_counts_and_fails(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(Path(snow_config.parent) / "repo")
    task = submit(store, repo, "budget")
    task_id = task["task_id"]

    verdict = delegation.record_execution_failure(store, task_id, "agent_failed", {})
    assert verdict["action"] == "retry" and verdict["attempt_count"] == 1
    row = store.get_task(task_id)
    assert row["state"] == "queued" and row["attempt_count"] == 1
    assert row["not_before"]  # the delay lives in the database

    verdict = delegation.record_execution_failure(store, task_id, "agent_failed", {})
    assert verdict["action"] == "retry" and verdict["attempt_count"] == 2

    verdict = delegation.record_execution_failure(store, task_id, "agent_failed", {})
    assert verdict["action"] == "failed"
    row = store.get_task(task_id)
    assert row["state"] == "failed"
    assert row["blocked_reason"] == "agent_failed"
    assert row["attempt_count"] == 3

    # failed is not counted again by a late duplicate failure record
    verdict = delegation.record_execution_failure(store, task_id, "agent_failed", {})
    assert verdict["action"] == "noop"
    assert store.get_task(task_id)["attempt_count"] == 3


def test_non_retryable_failure_fails_without_spending_retries(
    snow_config: Path,
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(Path(snow_config.parent) / "repo")
    task_id = submit(store, repo, "deterministic")["task_id"]
    verdict = delegation.record_execution_failure(
        store, task_id, "pending_commit_mismatch", {}
    )
    assert verdict["action"] == "failed" and verdict["non_retryable"] is True
    row = store.get_task(task_id)
    assert row["state"] == "failed"
    assert row["attempt_count"] == 0  # deterministic: no budget burned


def test_impossible_socket_path_fails_before_retry_or_launch(tmp_path, monkeypatch) -> None:
    from snow_agent.runtime.worker import Worker

    store = TaskStore(tmp_path / ("config-" * 12))
    task_id = submit(store, make_repo(tmp_path / "repo"), "too-long")["task_id"]
    monkeypatch.setattr(task_socket, "PATH_LIMIT", 32)
    if os.name == "nt":
        path = store.socket_path(task_id)
        task_socket.prepare(path, store.base_dir)
        assert path.parent == store.task_dir(task_id)
        return
    assert Worker(store, task_id).run() == 0
    view = delegation.show_task(task_id, store=store)
    assert view["state"] == "failed"
    assert view["error"]["code"] == "ipc_socket_path_too_long"
    assert str(store.base_dir) in view["error"]["message"]
    assert view["error"]["details"]["config_dir"] == str(store.base_dir)
    assert "SNOW_AGENT_CONFIG_DIR" in " ".join(view["next_steps"])
    assert f"task resume {task_id}" in " ".join(view["next_steps"])
    assert view["retry"]["attempts_used"] == 0
    assert view["retry"]["next_attempt_at"] is None
    assert store.attempts_for(task_id) == []


def test_socket_rejects_an_untrusted_short_directory(tmp_path, monkeypatch) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    root = tmp_path / "link"
    root.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(task_socket, "_SHORT_ROOT", root)
    monkeypatch.setattr(task_socket, "PATH_LIMIT", 1024)
    with pytest.raises(SnowError) as error:
        task_socket.prepare(root / "test.sock", tmp_path)
    assert error.value.code == "ipc_socket_dir_unsafe"
    assert not list(target.iterdir())


def test_dead_worker_socket_reclaimed_before_requeue(tmp_path) -> None:
    from snow_agent.runtime.daemon import _recover_dead_workers

    store = TaskStore(tmp_path / ("config-" * 12))
    task_id = submit(store, make_repo(tmp_path / "repo"), "dead-worker")["task_id"]
    store.update_task(task_id, state="running", stage="implement", worker_pid=None)
    path = store.socket_path(task_id)
    task_socket.prepare(path, store.base_dir)
    dead, _ = ipc.listen_sync(path)
    dead.close()
    try:
        assert ipc.endpoint_exists(path)
        _recover_dead_workers(store)
        assert store.get_task(task_id)["state"] == "queued"
        assert not path.exists()
    finally:
        path.unlink(missing_ok=True)


def test_stage_progress_and_resume_reset_budget(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(Path(snow_config.parent) / "repo")
    task_id = submit(store, repo, "reset-budget")["task_id"]
    store.update_task(task_id, state="running", stage="implement")
    delegation.record_execution_failure(store, task_id, "agent_failed", {})
    assert store.get_task(task_id)["attempt_count"] == 1
    # same-stage requeue (dead-worker recovery) keeps the budget
    store.requeue_task(task_id, stage="implement")
    assert store.get_task(task_id)["attempt_count"] == 1
    # forward stage progress opens a fresh per-stage budget
    store.set_stage(task_id, "commit")
    assert store.get_task(task_id)["attempt_count"] == 0
    delegation.record_execution_failure(store, task_id, "agent_failed", {})
    store.set_paused(task_id, "agent_failed", {})
    # user resume opens a new recovery cycle and keeps the history seq
    seq_before = store.get_task(task_id)["seq"]
    result = delegation.resume_task(task_id, store=store)
    assert result["state"] == "queued"
    row = store.get_task(task_id)
    assert row["attempt_count"] == 0
    assert row["resume_granted"] is True
    assert row["seq"] == seq_before


def test_resume_lands_at_queue_tail(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(Path(snow_config.parent) / "repo")
    first = submit(store, repo, "tail-1")["task_id"]
    second = submit(store, repo, "tail-2")["task_id"]
    store.set_paused(first, "agent_failed", {})
    assert delegation.blocking_task(store, store.get_task(second)) is None
    result = delegation.resume_task(first, store=store)
    assert result["state"] == "queued"
    # the resumed task now lines up behind the still-queued task
    assert delegation.blocking_task(store, store.get_task(first)) == second
    assert delegation.queue_position(store, store.get_task(first)) == 1
    assert delegation.queue_position(store, store.get_task(second)) == 0
    # a repeated resume of a queued task is rejected (no double-tail jumps)
    with pytest.raises(SnowError) as err:
        delegation.resume_task(first, store=store)
    assert err.value.code == "invalid_task_state"


# ---- stop / rollback ----------------------------------------------------------------


# ---- first start and plan source ---------------------------------------------------


def test_started_at_marks_first_execution_and_survives_retries(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "started-at")["task_id"]

    # queued: neither start nor end exists yet
    short = delegation.task_view(store.get_task(task_id), store=store, include_summary=False)
    assert short["started_at"] is None and short["terminal_at"] is None

    assert store.claim_task(task_id, 1234, "recycled-pid")
    first = store.get_task(task_id)["started_at"]
    assert first  # the first claim records the execution start

    # a retry cycle (requeue then claim again) must not refresh the start
    store.requeue_task(task_id)
    assert store.get_task(task_id)["started_at"] == first
    assert store.claim_task(task_id, 1235, "recycled-pid")
    assert store.get_task(task_id)["started_at"] == first

    # terminal: the end is recorded once, the start is kept
    store.mark_terminal(task_id, "completed")
    row = store.get_task(task_id)
    assert row["started_at"] == first and row["terminal_at"]
    end = row["terminal_at"]
    store.mark_terminal(task_id, "cancelled")  # a repeated terminal refreshes neither
    row = store.get_task(task_id)
    assert row["terminal_at"] == end and row["started_at"] == first

    # both survive into the list and show views
    view = delegation.show_task(task_id, store=store)
    assert view["started_at"] == first and view["terminal_at"] == end
    listed = delegation.list_tasks(view="history", store=store)["tasks"][0]
    assert listed["started_at"] == first and listed["terminal_at"] == end


def test_cancel_before_start_keeps_end_without_start(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "cancel-queued")["task_id"]
    assert store.cancel_queued_task(task_id)
    row = store.get_task(task_id)
    assert row["state"] == "cancelled"
    assert row["started_at"] is None and row["terminal_at"]  # end without a start
    view = delegation.show_task(task_id, store=store)
    assert view["started_at"] is None and view["terminal_at"] is not None


def test_source_path_persists_as_typed_and_dedup_keeps_original(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="src-path", store=store, source_path="./plans/B.md",
    )
    assert task["source_path"] == "./plans/B.md"  # kept exactly as typed
    # the same idempotency key returns the original task with its original path
    again = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="src-path", store=store, source_path="./plans/other.md",
    )
    assert again["task_id"] == task["task_id"]
    assert again["source_path"] == "./plans/B.md"
    # inline submissions carry no plan path
    inline = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="src-inline", store=store,
    )
    assert inline["source_path"] is None


def test_archive_keeps_started_at_and_source_path(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "arch-fields")["task_id"]
    store.update_task(task_id, source_path="./plans/A.md")
    store.claim_task(task_id, 4321, "recycled-pid")
    store.mark_terminal(task_id, "completed")
    for i in range(20):
        _finish(store, submit(store, repo, f"arch-fields-{i}")["task_id"])
    task_archive.maintain_retention(store)

    manifest = task_archive.find_archived(store, task_id)
    assert manifest["started_at"] and manifest["source_path"] == "./plans/A.md"
    assert manifest["terminal_at"]
    # show falls through to the archive and carries the same fields
    view = delegation.show_task(task_id, store=store)
    assert view["archived"] is True
    assert view["started_at"] == manifest["started_at"]
    assert view["terminal_at"] == manifest["terminal_at"]
    assert view["source_path"] == "./plans/A.md"
    # the archived history rows carry them too (oldest seq = last page)
    page = delegation.list_tasks(view="history", limit=20, store=store)
    page = delegation.list_tasks(
        view="history", limit=20, cursor=page["pagination"]["next_cursor"], store=store
    )
    row = next(t for t in page["tasks"] if t["task_id"] == task_id)
    assert row["started_at"] == manifest["started_at"]
    assert row["terminal_at"] == manifest["terminal_at"]
    assert row["source_path"] == "./plans/A.md"


# ---- rollback ----------------------------------------------------------------------


def test_rollback_restores_worktree_and_keeps_commits(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "rollback")["task_id"]
    freeze(store, task_id, repo)
    baseline = git("rev-parse", "HEAD", cwd=repo)
    store.update_task(task_id, state="running", stage="implement")
    attempt = store.create_attempt(task_id, "implement", "start")
    store.update_attempt(attempt["attempt_id"], agent_pid=None)

    # the task modified a tracked file and created a new one
    (repo / "README.md").write_text("changed by task\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
    # a completed commit must survive the rollback
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "finished part", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    (repo / "README.md").write_text("uncommitted task edit\n", encoding="utf-8")
    (repo / "src" / "extra.py").write_text("y = 2\n", encoding="utf-8")

    result = delegation.complete_stop(store, task_id, "cancel")
    assert result["state"] == "cancelled"
    assert git("rev-parse", "HEAD", cwd=repo) == head  # commit kept
    assert git("status", "--porcelain", cwd=repo) == ""  # worktree restored
    assert not (repo / "src" / "extra.py").exists()  # new file removed
    assert (repo / "README.md").read_text(encoding="utf-8") != "uncommitted task edit\n"
    assert baseline != head


def test_rollback_refuses_when_baseline_drifted(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "drift")["task_id"]
    freeze(store, task_id, repo)
    store.update_task(task_id, state="running", stage="implement")
    # HEAD moves onto an unrelated line: attribution becomes impossible
    git("checkout", "-q", "--orphan", "unrelated", cwd=repo)
    git("rm", "-q", "--cached", "README.md", cwd=repo)
    (repo / "README.md").write_text("unrelated history\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "unrelated", cwd=repo)
    (repo / "stray.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(SnowError) as err:
        delegation.rollback_task_changes(store, store.get_task(task_id))
    assert err.value.code == "stop_rollback_unsafe"
    assert store.get_task(task_id)["state"] == "running"  # untouched


def test_stop_of_dirty_preflight_keeps_request_pending(
    snow_config: Path, tmp_path: Path
) -> None:
    """Before the rollback baseline is frozen, dirty changes are not the task's."""
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "preflight-stop")["task_id"]
    (repo / "user.txt").write_text("user's own pending change\n", encoding="utf-8")
    store.update_task(task_id, state="running", stage="preflight")
    attempt = store.create_attempt(task_id, "preflight", "pending_commit")
    store.update_attempt(attempt["attempt_id"], agent_pid=None)
    with pytest.raises(SnowError) as err:
        delegation.complete_stop(store, task_id, "pause")
    assert err.value.code == "stop_rollback_unsafe"
    row = store.get_task(task_id)
    assert row["state"] == "running"  # stop not concluded
    # user resolves the attribution question; the same command now succeeds
    (repo / "user.txt").unlink()
    result = delegation.complete_stop(store, task_id, "pause")
    assert result["state"] == "paused"


def test_delete_removes_rows_dir_and_tombstones_key(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "delete-me")["task_id"]
    assert delegation.delete_task(task_id, store=store)["deleted"] is True
    assert store.find_task(task_id) is None
    assert not store.task_dir(task_id).exists()
    with pytest.raises(SnowError) as err:
        store.get_task(task_id)
    assert err.value.code == "task_not_found"
    # the idempotency key is a tombstone: the same key never executes again
    with pytest.raises(SnowError) as err:
        submit(store, repo, "delete-me")
    assert err.value.code == "task_deleted"
    # a different key works, and the seq was never reused
    fresh = submit(store, repo, "delete-me-2")
    assert fresh["seq"] > 1
    # repeated delete of the unknown id is a success with deleted=false
    assert delegation.delete_task(task_id, store=store)["deleted"] is False


def test_pause_and_cancel_without_worker_or_daemon(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "no-daemon")["task_id"]
    assert delegation.pause_task(task_id, store=store)["state"] == "paused"
    assert delegation.pause_task(task_id, store=store)["paused_now"] is False
    assert delegation.resume_task(task_id, store=store)["state"] == "queued"
    assert delegation.cancel_task(task_id, store=store)["state"] == "cancelled"
    assert store.get_task(task_id)["state"] == "cancelled"


def test_cancel_completed_records_previous_state(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "finished")["task_id"]
    store.mark_terminal(task_id, "completed")
    terminal_at = store.get_task(task_id)["terminal_at"]
    result = delegation.cancel_task(task_id, store=store)
    assert result["cancelled_now"] is True
    assert result["previous_state"] == "completed"
    row = store.get_task(task_id)
    assert row["state"] == "cancelled"
    assert row["terminal_at"] == terminal_at  # not refreshed by the late cancel


# ---- pagination ----------------------------------------------------------------------


def seed_page(store: TaskStore, repo: Path, count: int, prefix: str) -> list[dict]:
    return [submit(store, repo, f"{prefix}-{i}", plan=f"plan {i}") for i in range(count)]


def test_pagination_default_limit_and_traversal(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    for task in seed_page(store, repo, 13, "page"):
        _finish(store, task["task_id"])

    first = delegation.list_tasks(view="history", store=store)
    assert first["pagination"]["limit"] == 10
    assert first["pagination"]["has_more"] is True
    assert first["pagination"]["next_cursor"]
    assert [t["seq"] for t in first["tasks"]] == list(range(13, 3, -1))  # newest first
    second = delegation.list_tasks(
        view="history", cursor=first["pagination"]["next_cursor"], store=store
    )
    assert second["pagination"]["has_more"] is False
    assert second["pagination"]["next_cursor"] is None
    assert [t["seq"] for t in second["tasks"]] == [3, 2, 1]

    # a new submission does not squeeze into an ongoing traversal
    fresh = submit(store, repo, "page-new")
    third = delegation.list_tasks(
        view="history", cursor=first["pagination"]["next_cursor"], store=store
    )
    assert fresh["seq"] not in [t["seq"] for t in third["tasks"]]
    assert [t["seq"] for t in third["tasks"]] == [3, 2, 1]


def test_pagination_limit_bounds_and_cursor_validation(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    seed_page(store, repo, 2, "bounds")
    with pytest.raises(SnowError) as err:
        delegation.list_tasks(limit=0, store=store)
    assert err.value.code == "invalid_option_value"
    with pytest.raises(SnowError) as err:
        delegation.list_tasks(limit=21, store=store)
    assert err.value.code == "invalid_option_value"
    assert delegation.list_tasks(limit=20, store=store)["pagination"]["limit"] == 20
    with pytest.raises(SnowError) as err:
        delegation.list_tasks(cursor="not-a-cursor", store=store)
    assert err.value.code == "invalid_cursor"
    with pytest.raises(SnowError) as err:
        delegation.list_tasks(view="bogus", store=store)
    assert err.value.code == "invalid_option_value"
    # cursor/view mismatch is rejected
    seed_page(store, repo, 13, "bounds-more")
    first = delegation.list_tasks(store=store)  # the default queue view
    assert first["pagination"]["next_cursor"]
    with pytest.raises(SnowError) as err:
        delegation.list_tasks(
            cursor=first["pagination"]["next_cursor"], view="history", store=store
        )
    assert err.value.code == "invalid_cursor"
    # an empty page is a valid page, not "no tasks exist"
    result = delegation.list_tasks(cwd=str(tmp_path), store=store)
    assert result["tasks"] == []
    assert result["pagination"]["has_more"] is False


def test_queue_view_orders_by_execution_and_pages_by_position(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    a = submit(store, repo, "q-a")["task_id"]
    b = submit(store, repo, "q-b")["task_id"]
    c = submit(store, repo, "q-c")["task_id"]
    store.claim_task(a, 4321, "recycled-pid")  # running
    store.set_blocked(b, "probe")  # blocked mid-recovery, outside the queue
    assert delegation.pause_task(c, store=store)["state"] == "paused"  # holds no slot
    d = submit(store, repo, "q-d")["task_id"]  # queued behind

    # whoever runs first is listed first; the paused task lines up last
    assert [t["task_id"] for t in delegation.list_tasks(store=store)["tasks"]] == [
        a, d, c,
    ]
    # terminal tasks never appear in the queue view
    done = submit(store, repo, "q-done")["task_id"]
    _finish(store, done)
    ids = [t["task_id"] for t in delegation.list_tasks(store=store)["tasks"]]
    assert done not in ids and ids == [a, d, c]

    # pages walk the live order by position
    first = delegation.list_tasks(limit=2, store=store)
    assert [t["task_id"] for t in first["tasks"]] == [a, d]
    second = delegation.list_tasks(
        limit=2, cursor=first["pagination"]["next_cursor"], store=store
    )
    assert [t["task_id"] for t in second["tasks"]] == [c]
    assert second["pagination"]["has_more"] is False


def test_history_view_merges_hot_store_and_archive(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    for i in range(23):
        _finish(store, submit(store, repo, f"h-{i}")["task_id"])
    task_archive.maintain_retention(store)  # 20 terminal stay hot, 3 oldest archived

    first = delegation.list_tasks(view="history", limit=10, store=store)
    assert [t["seq"] for t in first["tasks"]] == list(range(23, 13, -1))
    assert all(t.get("archived") is None for t in first["tasks"])  # hot rows unmarked
    second = delegation.list_tasks(
        view="history", limit=10, cursor=first["pagination"]["next_cursor"], store=store
    )
    assert [t["seq"] for t in second["tasks"]] == list(range(13, 3, -1))
    third = delegation.list_tasks(
        view="history", limit=10, cursor=second["pagination"]["next_cursor"], store=store
    )
    assert [t["seq"] for t in third["tasks"]] == [3, 2, 1]
    assert [t.get("archived") for t in third["tasks"]] == [True, True, True]
    assert third["pagination"]["has_more"] is False

    # an active submission stays out of the history traversal
    live = submit(store, repo, "h-live")
    follow = delegation.list_tasks(
        view="history", cursor=second["pagination"]["next_cursor"], store=store
    )
    assert live["task_id"] not in [t["task_id"] for t in follow["tasks"]]


def test_pagination_sql_is_bounded(snow_config: Path, tmp_path: Path) -> None:
    """page_tasks never loads more than limit+1 rows."""
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    seed_page(store, repo, 25, "bounded")
    rows = store.page_tasks(limit=10, top_seq=store.max_seq())
    assert len(rows) == 11  # limit + one lookahead row
    assert [row["seq"] for row in rows] == list(range(25, 14, -1))


# ---- retention / archive -----------------------------------------------------------


def _finish(store: TaskStore, task_id: str) -> None:
    store.mark_terminal(task_id, "completed")


def test_retention_boundary_archives_oldest_beyond_20(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo_a = make_repo(tmp_path / "a")
    repo_b = make_repo(tmp_path / "b")
    # 19 finished tasks: nothing archived
    for i in range(19):
        _finish(store, submit(store, repo_a, f"r19-{i}")["task_id"])
    task_archive.maintain_retention(store)
    assert task_archive.archived_count(store) == 0
    # one more: still exactly at the window
    twentieth = submit(store, repo_a, "r19-20")["task_id"]
    _finish(store, twentieth)
    task_archive.maintain_retention(store)
    assert task_archive.archived_count(store) == 0
    # the 21st terminal task archives the oldest (cross-project cap included)
    for i in range(3):
        _finish(store, submit(store, repo_b, f"rB-{i}")["task_id"])
    task_archive.maintain_retention(store)
    assert task_archive.archived_count(store) == 3
    assert len(store.list_tasks()) == 20  # hot store still has 20 terminal rows

    # the newest history stays in the hot store; the oldest left it
    oldest = [row["seq"] for row in store.list_tasks()]
    assert min(oldest) == 4
    entries = task_archive.read_index(store)
    assert [entry["seq"] for entry in entries] == [3, 2, 1]
    manifest = task_archive.find_archived(store, entries[-1]["task_id"])
    assert manifest["state"] == "completed"

    # seq is never reused after the archive emptied the hot rows it held
    fresh = submit(store, repo_a, "after-archive")
    assert fresh["seq"] > 22


def test_archived_show_cancel_delete_and_idempotency(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task = submit(store, repo, "arch-key", plan="the archived plan")
    task_id = task["task_id"]
    _finish(store, task_id)
    for i in range(20):
        _finish(store, submit(store, repo, f"fill-{i}")["task_id"])
    task_archive.maintain_retention(store)
    assert task_archive.find_archived(store, task_id) is not None

    # show falls through to the archive with archived=true and a location
    view = delegation.show_task(task_id, store=store)
    assert view["archived"] is True
    assert view["state"] == "completed"
    assert Path(view["archive_path"]).is_dir()
    with pytest.raises(SnowError) as err:
        delegation.resume_task(task_id, store=store)
    assert err.value.code == "invalid_task_state"

    # the history view pages across the hot rows and the archive index
    listing = delegation.list_tasks(view="history", limit=20, store=store)
    assert listing["tasks"][0].get("archived") is None  # newest rows are hot
    tail = delegation.list_tasks(
        view="history", limit=20, cursor=listing["pagination"]["next_cursor"], store=store
    )
    assert tail["tasks"] and tail["tasks"][0]["archived"] is True

    # the original idempotency key returns the archived result, never re-runs
    again = submit(store, repo, "arch-key", plan="the archived plan")
    assert again["task_id"] == task_id
    assert again["archived"] is True
    with pytest.raises(SnowError) as err:
        submit(store, repo, "arch-key", plan="a different plan")
    assert err.value.code == "idempotency_conflict"

    # cancelling the archived completed task updates the archive side only
    result = delegation.cancel_task(task_id, store=store)
    assert result["archived"] is True
    assert delegation.show_task(task_id, store=store)["state"] == "cancelled"
    assert store.find_task(task_id) is None  # never re-inserted into the hot store

    # delete removes the archive, its index entry and tombstones the key
    assert delegation.delete_task(task_id, store=store)["deleted"] is True
    assert task_archive.find_archived(store, task_id) is None
    assert not any(e["task_id"] == task_id for e in task_archive.read_index(store))
    with pytest.raises(SnowError) as err:
        submit(store, repo, "arch-key", plan="the archived plan")
    assert err.value.code == "task_deleted"


def test_archive_excludes_sockets_and_rebuilds_index(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "archive-hygiene")["task_id"]
    # a stale socket and a worker log exist for the task
    socket_file = store.task_dir(task_id) / "task.sock"
    socket_file.write_text("", encoding="utf-8")
    worker_log = store.logs_dir / f"worker-{task_id}.log"
    worker_log.write_text("worker diagnostics\n", encoding="utf-8")
    _finish(store, task_id)
    for i in range(20):
        _finish(store, submit(store, repo, f"hygiene-fill-{i}")["task_id"])
    task_archive.maintain_retention(store)

    archive_dir = task_archive.task_archive_dir(store, task_id)
    assert (archive_dir / "manifest.json").is_file()
    assert (archive_dir / "input.md").is_file()  # protected plan snapshot
    assert not (archive_dir / "task.sock").exists()
    assert (archive_dir / "worker.log").is_file()  # task-exclusive log migrated
    assert not worker_log.exists()
    for name in ("task", "attempts", "reports", "repos", "steps", "request"):
        assert (archive_dir / f"{name}.json").is_file()
    assert_private(archive_dir / "input.md", 0o600)

    # the index is rebuildable from the manifests alone
    (store.logs_dir / "tasks" / "index.jsonl").unlink()
    entries = task_archive.read_index(store)
    assert entries == []
    rebuilt = task_archive.rebuild_index(store)
    assert [entry["task_id"] for entry in rebuilt] == [
        entry["task_id"] for entry in task_archive.page_archived(store, limit=50)
    ]
    listing = delegation.list_tasks(view="history", store=store)
    assert listing["tasks"]


def test_daemon_status_counts_paused_and_archived(snow_config: Path, tmp_path: Path) -> None:
    from snow_agent.runtime.daemon import DaemonControl

    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    queued_id = submit(store, repo, "status-q")["task_id"]
    paused_id = submit(store, repo, "status-p")["task_id"]
    store.set_paused(paused_id, "paused_by_user", {})
    _finish(store, submit(store, repo, "status-c")["task_id"])
    for i in range(20):
        _finish(store, submit(store, repo, f"status-fill-{i}")["task_id"])
    task_archive.maintain_retention(store)
    status = DaemonControl(store).status()
    assert status["tasks"]["queued"] == 1
    assert status["tasks"]["paused"] == 1
    assert status["tasks"]["completed"] == 20
    assert status["tasks"]["archived"] == 1
    assert queued_id  # (silences linters; the ids are asserted via counts)


# ---- schema migration ----------------------------------------------------------------


def _make_v1_database(path: Path) -> None:
    """A hand-rolled schema-version-1 store with one live legacy task."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '1');
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, seq INTEGER NOT NULL,
            project_key TEXT NOT NULL, agent TEXT NOT NULL, workflow TEXT NOT NULL,
            input_path TEXT NOT NULL, input_sha256 TEXT NOT NULL,
            state TEXT NOT NULL, stage TEXT NOT NULL, session_id TEXT,
            blocked_reason TEXT, blocked_detail TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            resume_granted INTEGER NOT NULL DEFAULT 0,
            worker_pid INTEGER, worker_started_at TEXT, not_before TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
            stage TEXT NOT NULL, round_no INTEGER NOT NULL, kind TEXT NOT NULL,
            agent_pid INTEGER, agent_started_at TEXT, deadline_at TEXT,
            report_token_digest TEXT, state TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE reports (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, stage TEXT NOT NULL,
            evidence_sha256 TEXT NOT NULL, evidence_path TEXT NOT NULL,
            receipt_id TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(task_id, attempt_id, stage));
        CREATE TABLE repos (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, repo_path TEXT NOT NULL, git_dir TEXT NOT NULL,
            common_dir TEXT NOT NULL, baseline_head TEXT NOT NULL,
            baseline_branch TEXT, ordinal INTEGER NOT NULL,
            UNIQUE(task_id, repo_path));
        CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL,
            detail TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE requests (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            task_id TEXT NOT NULL, created_at TEXT NOT NULL);
        """
    )
    conn.execute(
        "INSERT INTO tasks(task_id, seq, project_key, agent, workflow, input_path,"
        " input_sha256, state, stage, cancel_requested, created_at, updated_at)"
        " VALUES('t-legacy0000000001', 7, '/proj', 'codex', 'coding', '/in.md',"
        " 'a', 'completed', 'finalize', 1, '2026-01-01T00:00:00+00:00',"
        " '2026-01-02T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO requests(key, fingerprint, task_id, created_at)"
        " VALUES('legacy-key', 'fp', 't-legacy0000000001', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_v1_store_migrates_in_place_with_backup(snow_config: Path) -> None:
    db_path = snow_config / "tasks.sqlite3"
    _make_v1_database(db_path)
    store = TaskStore()
    store.init()

    with store.connect() as conn:
        assert store._read_schema_version(conn) == SCHEMA_VERSION
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_id='t-legacy0000000001'"
        ).fetchone()
    task = store._task_from_row(row)
    # legacy rows keep their identity and gain the v2 fields
    assert task["seq"] == 7 and task["queue_seq"] == 7  # enqueue order backfill
    assert task["state"] == "completed"
    assert task["terminal_at"] == "2026-01-02T00:00:00+00:00"  # one-time backfill
    assert task["stop_request"] == "cancel"  # legacy cancel intent carried over
    assert task["started_at"] is None  # no attempt rows: honestly unknown
    assert task["source_path"] is None  # legacy rows carry no caller path
    # re-init is idempotent and does not create more backups
    store.init()
    store.init()
    backups = [
        p for p in snow_config.iterdir()
        if p.name.startswith("tasks.sqlite3.") and "backup" in p.name
    ]
    assert len(backups) == 1
    # the counter starts above every hot and archived seq
    repo_path = Path(snow_config.parent) / "mig-repo"
    repo_path.mkdir(parents=True, exist_ok=True)
    with open(repo_path / "dummy", "w", encoding="utf-8") as fh:
        fh.write("not a git repo; submit needs a real one - use queued rows instead")
    fresh = store.create_task(
        project_key="/proj", agent="codex", workflow="coding",
        input_path="i", input_sha256="a", idempotency_key="post-migration",
        fingerprint="f",
    )
    assert fresh["seq"] == 8


def _make_v2_database(path: Path) -> None:
    """A hand-rolled schema-version-2 store: one executed task, one never started."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '2');
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, seq INTEGER NOT NULL,
            project_key TEXT NOT NULL, agent TEXT NOT NULL, workflow TEXT NOT NULL,
            input_path TEXT NOT NULL, input_sha256 TEXT NOT NULL,
            state TEXT NOT NULL, stage TEXT NOT NULL, session_id TEXT,
            blocked_reason TEXT, blocked_detail TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            resume_granted INTEGER NOT NULL DEFAULT 0,
            worker_pid INTEGER, worker_started_at TEXT, not_before TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            queue_seq INTEGER, attempt_count INTEGER NOT NULL DEFAULT 0,
            terminal_at TEXT, stop_request TEXT
        );
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
            stage TEXT NOT NULL, round_no INTEGER NOT NULL, kind TEXT NOT NULL,
            agent_pid INTEGER, agent_started_at TEXT, deadline_at TEXT,
            report_token_digest TEXT, state TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE reports (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, stage TEXT NOT NULL,
            evidence_sha256 TEXT NOT NULL, evidence_path TEXT NOT NULL,
            receipt_id TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(task_id, attempt_id, stage));
        CREATE TABLE repos (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, repo_path TEXT NOT NULL, git_dir TEXT NOT NULL,
            common_dir TEXT NOT NULL, baseline_head TEXT NOT NULL,
            baseline_branch TEXT, ordinal INTEGER NOT NULL,
            UNIQUE(task_id, repo_path));
        CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL,
            detail TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE requests (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            task_id TEXT NOT NULL, created_at TEXT NOT NULL);
        """
    )
    conn.executemany(
        "INSERT INTO tasks(task_id, seq, queue_seq, project_key, agent, workflow,"
        " input_path, input_sha256, state, stage, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("t-v2ran0000000001", 1, 1, "/proj", "codex", "coding", "/in.md", "a",
             "completed", "finalize", "2026-01-01T00:00:00+00:00",
             "2026-01-01T01:00:00+00:00"),
            ("t-v2never000000001", 2, 2, "/proj", "codex", "coding", "/in2.md", "b",
             "cancelled", "preflight", "2026-01-01T02:00:00+00:00",
             "2026-01-01T02:30:00+00:00"),
        ],
    )
    # a v2 row cancelled before its first claim: terminal_at was set live
    conn.execute(
        "UPDATE tasks SET terminal_at='2026-01-01T02:30:00+00:00'"
        " WHERE task_id='t-v2never000000001'"
    )
    conn.execute(
        "INSERT INTO attempts(attempt_id, task_id, stage, round_no, kind, state,"
        " created_at, updated_at) VALUES('a-v2-1', 't-v2ran0000000001',"
        " 'preflight', 1, 'start', 'finished', '2026-01-01T00:05:00+00:00',"
        " '2026-01-01T00:40:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_v2_store_migrates_to_v3_and_backfills_started_at(snow_config: Path) -> None:
    db_path = snow_config / "tasks.sqlite3"
    _make_v2_database(db_path)
    store = TaskStore()
    store.init()

    with store.connect() as conn:
        assert store._read_schema_version(conn) == SCHEMA_VERSION
        rows = {
            row["task_id"]: row
            for row in conn.execute("SELECT * FROM tasks").fetchall()
        }
    ran = store._task_from_row(rows["t-v2ran0000000001"])
    never = store._task_from_row(rows["t-v2never000000001"])
    # the first attempt row is the trusted record of a legacy execution start
    assert ran["started_at"] == "2026-01-01T00:05:00+00:00"
    # a task that never started an attempt keeps an honest NULL
    assert never["started_at"] is None
    assert never["terminal_at"] == "2026-01-01T02:30:00+00:00"  # v2 backfill kept
    assert ran["source_path"] is None and never["source_path"] is None
    # re-init is idempotent and does not create more backups
    store.init()
    backups = [
        p for p in snow_config.iterdir()
        if p.name.startswith("tasks.sqlite3.") and "backup" in p.name
    ]
    assert len(backups) == 1


def test_future_schema_version_is_refused(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    with store.connect() as conn:
        conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
    with pytest.raises(SnowError) as err:
        TaskStore().init()
    assert err.value.code == "task_store_version_too_new"


def test_pause_rollback_invalidates_dependent_report(
    snow_config: Path, tmp_path: Path
) -> None:
    """Pausing after an accepted implementation rolls the work back; the
    report that described it must not authorize a commit on resume."""
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "pause-invalidate")["task_id"]
    freeze(store, task_id, repo)
    store.update_task(task_id, state="running", stage="implement")
    attempt = store.create_attempt(task_id, "implement", "start")
    evidence = store.task_dir(task_id) / "products" / "implemented.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    body = '{"schema_version":1}'
    evidence.write_text(body, encoding="utf-8")
    report, _ = store.record_report(
        task_id=task_id, attempt_id=attempt["attempt_id"], stage="implemented",
        evidence_sha256=sha256_hex(body.encode()),
        evidence_path=str(evidence),
    )
    snapshot = task_git.snapshot_repo(repo)
    store.add_step(
        task_id, "implement", "implementation_accepted",
        {"evidence_sha256": report["evidence_sha256"],
         "snapshots": [snapshot.to_dict()]},
    )
    assert task_ipc.implementation_ready(store, task_id)
    # the implementation's uncommitted work is still in the worktree
    (repo / "src").mkdir()
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")

    result = delegation.pause_task(task_id, store=store)
    assert result["state"] == "paused"
    assert git("status", "--porcelain", cwd=repo) == ""  # rolled back
    assert not (repo / "src" / "feature.py").exists()
    assert delegation.implementation_invalidated(store, task_id)

    verdict = delegation.verify_task(store.get_task(task_id), store=store)
    assert verdict["action"] == "requeue"
    assert verdict["stage"] == "implement"  # restart the implementation, not commit
    resumed = delegation.resume_task(task_id, store=store)
    assert resumed["stage"] == "implement"


def _make_v3_database(path: Path) -> None:
    """A hand-rolled schema-version-3 store without attempts.credential_expires_at."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '3');
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, seq INTEGER NOT NULL,
            project_key TEXT NOT NULL, agent TEXT NOT NULL, workflow TEXT NOT NULL,
            input_path TEXT NOT NULL, input_sha256 TEXT NOT NULL,
            state TEXT NOT NULL, stage TEXT NOT NULL, session_id TEXT,
            blocked_reason TEXT, blocked_detail TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            resume_granted INTEGER NOT NULL DEFAULT 0,
            worker_pid INTEGER, worker_started_at TEXT, not_before TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            queue_seq INTEGER, attempt_count INTEGER NOT NULL DEFAULT 0,
            terminal_at TEXT, started_at TEXT, source_path TEXT, stop_request TEXT
        );
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
            stage TEXT NOT NULL, round_no INTEGER NOT NULL, kind TEXT NOT NULL,
            agent_pid INTEGER, agent_started_at TEXT, deadline_at TEXT,
            report_token_digest TEXT, state TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE reports (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, stage TEXT NOT NULL,
            evidence_sha256 TEXT NOT NULL, evidence_path TEXT NOT NULL,
            receipt_id TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(task_id, attempt_id, stage));
        CREATE TABLE repos (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, repo_path TEXT NOT NULL, git_dir TEXT NOT NULL,
            common_dir TEXT NOT NULL, baseline_head TEXT NOT NULL,
            baseline_branch TEXT, ordinal INTEGER NOT NULL,
            UNIQUE(task_id, repo_path));
        CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL,
            detail TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE requests (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            task_id TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE request_tombstones (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            task_id TEXT NOT NULL, created_at TEXT NOT NULL);
        """
    )
    conn.execute(
        "INSERT INTO tasks(task_id, seq, queue_seq, project_key, agent, workflow,"
        " input_path, input_sha256, state, stage, created_at, updated_at)"
        " VALUES('t-v3task0000000001', 1, 1, '/proj', 'zcode', 'coding', '/in.md',"
        " 'a', 'running', 'implement', '2026-01-01T00:00:00+00:00',"
        " '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO attempts(attempt_id, task_id, stage, round_no, kind, state,"
        " created_at, updated_at) VALUES('a-v3-1', 't-v3task0000000001',"
        " 'implement', 1, 'start', 'active', '2026-01-01T00:01:00+00:00',"
        " '2026-01-01T00:01:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_v3_store_migrates_to_v4_with_credential_expires_at(snow_config: Path) -> None:
    db_path = snow_config / "tasks.sqlite3"
    _make_v3_database(db_path)
    store = TaskStore()
    store.init()

    with store.connect() as conn:
        assert store._read_schema_version(conn) == SCHEMA_VERSION
    attempt = store.get_attempt("a-v3-1")
    assert attempt["credential_expires_at"] is None
    store.update_attempt("a-v3-1", credential_expires_at="2027-01-15T08:00:00+00:00")
    assert store.get_attempt("a-v3-1")["credential_expires_at"] == "2027-01-15T08:00:00+00:00"
    store.init()
    backups = [
        p for p in snow_config.iterdir()
        if p.name.startswith("tasks.sqlite3.") and "backup" in p.name
    ]
    assert len(backups) == 1


def test_v4_store_migrates_to_v5_with_title_column(snow_config: Path) -> None:
    """A hand-rolled schema-version-4 store gains tasks.title, rows stay NULL."""
    db_path = snow_config / "tasks.sqlite3"
    _make_v3_database(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE attempts ADD COLUMN credential_expires_at TEXT")
    conn.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    store = TaskStore()
    store.init()
    with store.connect() as conn:
        assert store._read_schema_version(conn) == SCHEMA_VERSION
    legacy = store.get_task("t-v3task0000000001")
    assert legacy["title"] is None  # existing rows are not backfilled
    store.update_task("t-v3task0000000001", title="补上的标题")
    assert store.get_task("t-v3task0000000001")["title"] == "补上的标题"

    repo = make_repo(snow_config / "repo")
    fresh = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan", title="新任务标题",
        idempotency_key="v5-fresh", store=store,
    )
    assert fresh["title"] == "新任务标题"
    assert store.get_task(fresh["task_id"])["title"] == "新任务标题"
    store.init()  # re-init is idempotent and does not create more backups
    backups = [
        p for p in snow_config.iterdir()
        if p.name.startswith("tasks.sqlite3.") and "backup" in p.name
    ]
    assert len(backups) == 1


def test_archive_and_history_preserve_title(snow_config: Path, tmp_path: Path) -> None:
    """The title travels into the manifest, the index and the archived views."""
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan", title="修复长轮次凭据",
        idempotency_key="arch-title", store=store,
    )["task_id"]
    _finish(store, task_id)
    for i in range(20):
        _finish(store, submit(store, repo, f"arch-title-fill-{i}")["task_id"])
    task_archive.maintain_retention(store)
    manifest = task_archive.find_archived(store, task_id)
    assert manifest["title"] == "修复长轮次凭据"
    entries = {e["task_id"]: e for e in task_archive.read_index(store)}
    assert entries[task_id]["title"] == "修复长轮次凭据"

    view = delegation.show_task(task_id, store=store)
    assert view["title"] == "修复长轮次凭据"
    listed = delegation.list_tasks(view="history", limit=20, store=store)
    tail = delegation.list_tasks(
        view="history", limit=20, cursor=listed["pagination"]["next_cursor"], store=store
    )
    row = next(t for t in tail["tasks"] if t["task_id"] == task_id)
    assert row["title"] == "修复长轮次凭据"

    # a pre-title archive manifest without the key reads as an untitled task
    directory = task_archive.task_archive_dir(store, task_id)
    manifest_path = directory / "manifest.json"
    stripped = json.loads(manifest_path.read_text(encoding="utf-8"))
    stripped.pop("title")
    manifest_path.write_text(json.dumps(stripped, ensure_ascii=False), encoding="utf-8")
    task_archive.rebuild_index(store)
    view = delegation.show_task(task_id, store=store)
    assert view["title"] is None
    entries = {e["task_id"]: e for e in task_archive.read_index(store)}
    assert entries[task_id]["title"] is None


def test_credential_expired_is_non_retryable_with_guidance(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task_id = submit(store, repo, "cred-loop")["task_id"]
    attempt = store.create_attempt(task_id, "implement", "start")
    store.update_attempt(
        attempt["attempt_id"], credential_expires_at="2027-01-15T08:00:00+00:00"
    )
    store.add_step(
        task_id,
        "implement",
        "credential_expired_recovery",
        {
            "attempt_id": attempt["attempt_id"],
            "round_no": 1,
            "continuation": "continue",
            "credential_expires_at": "2027-01-15T08:00:00+00:00",
            "recovery_count": 1,
            "rapid_failures": 0,
        },
    )
    verdict = delegation.record_execution_failure(
        store,
        task_id,
        "credential_expired",
        {"stage": "implement", "credential_expires_at": "2027-01-15T08:00:00+00:00"},
    )
    assert verdict["action"] == "failed" and verdict["non_retryable"] is True
    row = store.get_task(task_id)
    assert row["state"] == "failed"
    assert row["attempt_count"] == 0
    view = delegation.show_task(task_id, store=store)
    assert view["error"]["code"] == "credential_expired"
    assert view["credential_recovery"] == {
        "count": 1,
        "latest_credential_expires_at": "2027-01-15T08:00:00+00:00",
    }
    assert any(
        "ZCode Desktop login" in step and "task resume" in step for step in view["next_steps"]
    )


def test_is_rapid_credential_failure_boundary_cases() -> None:
    # Ran longer than fast-fail window -> normal expiry, not rapid.
    assert delegation.is_rapid_credential_failure(
        duration_s=65.0,
        started_wall_s=1000.0,
        ended_wall_s=1065.0,
        credential_expires_at="2027-01-15T08:00:00+00:00",
        previous_expires_at=None,
        fast_fail_window_s=60.0,
    ) is False
    # Fresh future token (1s TTL) ran until its expiry -> normal expiry, not rapid.
    assert delegation.is_rapid_credential_failure(
        duration_s=1.1,
        started_wall_s=1800000000.0,
        ended_wall_s=1800000001.1,
        credential_expires_at="2027-01-15T08:00:01+00:00",
        previous_expires_at="2027-01-15T08:00:00+00:00",
        fast_fail_window_s=60.0,
    ) is False
    # Fresh 5h token failed after 2s (long before its expiry) -> rapid failure.
    assert delegation.is_rapid_credential_failure(
        duration_s=2.0,
        started_wall_s=1800000000.0,
        ended_wall_s=1800000002.0,
        credential_expires_at="2027-01-15T13:00:00+00:00",
        previous_expires_at="2027-01-15T08:00:00+00:00",
        fast_fail_window_s=60.0,
    ) is True
    # Server returned the exact same expired token -> rapid failure.
    assert delegation.is_rapid_credential_failure(
        duration_s=1.0,
        started_wall_s=1800000001.0,
        ended_wall_s=1800000002.0,
        credential_expires_at="2027-01-15T08:00:00+00:00",
        previous_expires_at="2027-01-15T08:00:00+00:00",
        fast_fail_window_s=60.0,
    ) is True
    # Missing expiry metadata + short duration -> rapid failure.
    assert delegation.is_rapid_credential_failure(
        duration_s=2.0,
        started_wall_s=1800000000.0,
        ended_wall_s=1800000002.0,
        credential_expires_at=None,
        previous_expires_at=None,
        fast_fail_window_s=60.0,
    ) is True


def test_failures_leave_queue_and_resume_at_tail(snow_config, tmp_path):
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    legacy, failed, blocked, unknown, manual, follow = [
        submit(store, repo, f"history-{i}")["task_id"] for i in range(6)
    ]
    store.set_paused(legacy, "missing_report")
    store.set_failed(failed, "agent_failed")
    store.set_blocked(blocked, "delivery_diverged")
    store.set_unknown(unknown, "lost_worker")
    delegation.pause_task(manual, store=store)
    queue = delegation.list_tasks(store=store)["tasks"]
    assert [t["task_id"] for t in queue] == [follow, manual]
    assert store.state_counts()["failed"] == 2
    assert store.state_counts()["paused"] == 1
    assert store.claim_task(follow, 123, "now")
    first = delegation.list_tasks(view="failed", limit=2, store=store)
    second = delegation.list_tasks(
        view="failed", limit=2, cursor=first["pagination"]["next_cursor"], store=store
    )
    assert [t["task_id"] for t in first["tasks"] + second["tasks"]] == [
        unknown, blocked, failed, legacy,
    ]
    assert second["tasks"][-1]["error_code"] == "missing_report"
    assert second["tasks"][-1]["state"] == "failed"
    assert len(delegation.list_tasks(view="history", store=store)["tasks"]) == 4
    assert delegation.resume_task(failed, store=store)["state"] == "queued"
    assert delegation.show_task(failed, store=store)["blocked_by"] == follow
    assert store.get_task(failed)["blocked_reason"] is None
    assert len(delegation.list_tasks(view="failed", store=store)["tasks"]) == 3


def test_recover_binary_and_staged_changes_without_overwriting_later_edits(snow_config, tmp_path):
    from snow_agent.core import task_checkpoint

    repo = make_repo(tmp_path / "repo").resolve()
    store = TaskStore()
    task_id = submit(store, repo, "save")["task_id"]
    freeze(store, task_id, repo)
    store.update_task(task_id, state="running", stage="implement")
    task = store.get_task(task_id)
    readme = repo / "README.md"
    readme.write_text("staged\n")
    git("add", "README.md", cwd=repo)
    readme.write_text("unstaged\n")
    binary = repo / "new file.dat"
    binary.write_bytes(b"\0\xff\r\n")
    task_checkpoint.save(store, task)
    assert git("status", "--porcelain", cwd=repo) == ""
    readme.write_text("user change\n")
    with pytest.raises(SnowError, match="restore_conflict"):
        task_checkpoint.restore(store, task)
    assert readme.read_text() == "user change\n" and not binary.exists()
    git("checkout", "--", "README.md", cwd=repo)
    task_checkpoint.restore(store, task)
    assert git("show", ":README.md", cwd=repo) == "staged"
    assert readme.read_text() == "unstaged\n"
    assert binary.read_bytes() == b"\0\xff\r\n"
    assert task_checkpoint.pending(store, task_id) is None
    task_checkpoint.save(store, task)
    store.set_failed(task_id, "agent_failed")
    readme.write_text("later user change\n")
    delegation.cancel_task(task_id, store=store)
    assert readme.read_text() == "later user change\n"


def test_failed_commit_keeps_unrelated_staged_files(snow_config, tmp_path):
    from snow_agent.core import task_checkpoint

    repo = make_repo(tmp_path / "repo").resolve()
    store = TaskStore()
    task_id = submit(store, repo, "accepted")["task_id"]
    freeze(store, task_id, repo)
    store.update_task(task_id, state="running", stage="commit")
    (repo / "feature.py").write_text("new code\n")
    accepted = task_git.snapshot_repo(repo)
    store.add_step(task_id, "implement", "implementation_accepted", {
        "snapshots": [accepted.to_dict()],
    })
    (repo / "notes.md").write_text("my notes\n")
    git("add", "notes.md", cwd=repo)
    task_checkpoint.save(store, store.get_task(task_id))
    assert git("status", "--porcelain", cwd=repo) == "A  notes.md"
    assert git("show", ":notes.md", cwd=repo) == "my notes"
    store.set_failed(task_id, "agent_failed")
    with pytest.raises(SnowError, match="invalid_stage"):
        task_ipc.submit_local_report(task_id, "implemented", summary="late report")
    assert store.get_task(task_id)["state"] == "failed"


def test_free_exit_cannot_pass_pending_instruction(snow_config, tmp_path):
    from snow_agent.core import services, task_addenda
    from snow_agent.runtime.worker import Worker

    store = TaskStore()
    task_id = delegation.submit_task(
        cwd=str(tmp_path), agent="snow", workflow="free", input_text="plan",
        idempotency_key="late-append", store=store,
    )["task_id"]
    store.update_task(task_id, state="running", stage="implement", attempt_count=1)
    worker = Worker(store, task_id)
    attempt = store.create_attempt(task_id, "implement", "start")
    store.finish_attempt(attempt["attempt_id"], "done")
    services.append_delegation(task_id, message="late instruction")
    assert not worker._advance_stage(store.get_task(task_id), "finalize")
    assert store.get_task(task_id)["stage"] == "implement"
    assert store.get_task(task_id)["attempt_count"] == 1
    next_attempt = store.create_attempt(task_id, "implement", "addendum")
    task_addenda.record_applied(store, next_attempt, 1, "prompt")
    store.finish_attempt(next_attempt["attempt_id"], "done")
    assert worker._advance_stage(store.get_task(task_id), "finalize")
    assert store.get_task(task_id)["stage"] == "finalize"
