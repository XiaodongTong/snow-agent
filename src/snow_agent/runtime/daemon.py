"""Task daemon: single-instance scheduler for the delegation queue.

The daemon owns no task truth - SQLite does. Each tick it finishes persisted
stop requests for tasks without a live worker, re-verifies tasks whose worker
died, maintains the terminal-history retention window, then spawns one worker
process per eligible queued task (workers enforce the project FIFO and
repository locks themselves at claim time; backoff delays live in the
database as ``not_before``). Paused tasks are never scheduled and never hold
a project queue slot. Stopping the daemon stops scheduling only; running
workers keep their locks and finish their rounds.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..core import daemon_state, delegation, task_archive, task_locks
from ..core import platform_fs as fs
from ..core import platform_proc as pp
from ..core.errors import SnowError
from ..core.platform_locks import (
    lock_fd,
    open_lock,
    unlock_fd,
)
from ..core.runtime_exec import module_command
from ..core.task_store import TASK_STATES, TaskStore
from ..core.util import process_alive

TICK_S = delegation.env_float("SNOW_DAEMON_TICK_S", 1.0)
START_TIMEOUT_S = 15.0

_STOP = {"requested": False}


def _lock_path(store: TaskStore) -> Path:
    return store.base_dir / "daemon.lock"


def _occupied_workspaces_safe(store: TaskStore) -> list[dict[str, Any]]:
    """Workspaces of this store's tasks held by another config directory.

    Best-effort: probe failures leave the section empty instead of failing
    the command.
    """
    try:
        return task_locks.occupied_workspaces(store)
    except Exception:  # noqa: BLE001 - status must never fail over lock probes
        return []


class DaemonControl:
    """Client-side operations shared by the CLI (start/stop/status)."""

    def __init__(self, store: TaskStore | None = None) -> None:
        self.store = store or TaskStore()

    def running_pid(self) -> int | None:
        return daemon_state.running_pid(self.store.base_dir)

    def is_running(self) -> bool:
        return self.running_pid() is not None

    def status(self) -> dict[str, Any]:
        pid = self.running_pid()
        counts = dict.fromkeys(TASK_STATES, 0)
        active: list[dict[str, Any]] = []
        try:
            self.store.init()
            counts.update(self.store.state_counts())
            counts["archived"] = task_archive.archived_count(self.store)
            for task in self.store.running_tasks():
                active.append(
                    {
                        "task_id": task["task_id"],
                        "stage": task["stage"],
                        "project": task["project_key"],
                        "worker_pid": task.get("worker_pid"),
                    }
                )
        except SnowError:
            pass
        status: dict[str, Any] = {
            "running": pid is not None,
            "pid": pid,
            "tasks": counts,
            "active": active,
            "occupied": _occupied_workspaces_safe(self.store),
        }
        status["jobs"] = _jobs_counts()
        if pid is None:
            status["next_steps"] = ["Run 'snow-agent daemon start' to begin scheduling."]
        return status

    def start(self) -> dict[str, Any]:
        existing = self.running_pid()
        if existing is not None:
            return {
                "started": False,
                "already_running": True,
                "pid": existing,
                "occupied": _occupied_workspaces_safe(self.store),
            }
        self.store.ensure_layout()
        log_path = self.store.logs_dir / "daemon.log"
        log = open(log_path, "ab", buffering=0)
        try:
            fs.chmod_private(log_path, 0o600)
        except OSError:
            pass
        argv = module_command("snow_agent.runtime.daemon", "--run")
        try:
            pp.spawn_detached(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(self.store.base_dir) if pp.WINDOWS else "/",
            )
        finally:
            log.close()
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            pid = self.running_pid()
            if pid is not None:
                return {
                    "started": True,
                    "already_running": False,
                    "pid": pid,
                    "occupied": _occupied_workspaces_safe(self.store),
                }
            time.sleep(0.25)
        raise SnowError(
            "daemon_start_failed",
            "The daemon process did not become ready in time.",
            next_steps=(
                f"Inspect {self.store.logs_dir / 'daemon.log'} for the failure.",
            ),
        )

    def stop(self) -> dict[str, Any]:
        pid = self.running_pid()
        if pid is None:
            return {"stopped": False, "was_running": False}
        try:
            if pp.WINDOWS:
                (self.store.base_dir / "daemon.stop").write_text(str(pid), encoding="ascii")
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError as err:
            raise SnowError(
                "daemon_stop_failed",
                f"Signalling the daemon failed: {err}",
                next_steps=(f"Check whether pid {pid} is still running.",),
            ) from err
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if not process_alive(pid):
                return {"stopped": True, "was_running": True}
            time.sleep(0.25)
        return {"stopped": False, "was_running": True, "note": "daemon still exiting"}


def _jobs_counts() -> dict[str, Any]:
    """A read-only jobs overview for 'daemon status'; absent store stays quiet."""
    try:
        from ..core.job_store import jobs_overview

        return jobs_overview()
    except Exception:  # noqa: BLE001 - status must never fail over jobs
        return {"status": "unknown", "total": 0, "enabled": 0, "running": 0}


def _request_stop(signum, frame) -> None:  # noqa: ARG001
    _STOP["requested"] = True


def _hold_instance_lock(store: TaskStore):
    """Acquire the single-instance lock; returns the held fd or None."""
    store.ensure_layout()
    fd = open_lock(_lock_path(store))
    try:
        if lock_fd(fd, blocking=False):
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _spawn_worker(store: TaskStore, task: dict[str, Any]) -> int:
    log_path = store.logs_dir / f"worker-{task['task_id']}.log"
    log = open(log_path, "ab", buffering=0)
    try:
        fs.chmod_private(log_path, 0o600)
    except OSError:
        pass
    try:
        proc = pp.spawn_detached(
            module_command("snow_agent.runtime.worker", task["task_id"]),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(store.base_dir) if pp.WINDOWS else "/",
        )
    finally:
        log.close()
    if pp.WINDOWS:
        _WORKERS.append(proc)
    return proc.pid


_WORKERS: list[subprocess.Popen] = []


def _reap_children() -> None:
    """Reap finished worker children so liveness checks see them as gone."""
    if pp.WINDOWS:
        _WORKERS[:] = [child for child in _WORKERS if child.poll() is None]
        return
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _job_hook(phase: str) -> None:
    """Run one job-scheduler phase inside its own exception boundary.

    Job-store failures (missing file, corrupt rows, spawn errors) never
    touch the delegation scheduling around them.
    """
    try:
        from ..core.job_scheduler import recover_dead_runs, tick
        from ..core.job_store import JobStore

        jobs = JobStore()
        if phase == "recover":
            recover_dead_runs(jobs)
        else:
            tick(jobs)
    except Exception:  # noqa: BLE001 - isolation is the whole point
        return


def _apply_recovery(store: TaskStore, task: dict[str, Any], verdict: dict[str, Any]) -> None:
    action = verdict.get("action")
    if action in (None, "hold"):
        return
    if action == "blocked" and task["state"] == "blocked":
        return  # still waiting (e.g. agent process group alive)
    print(
        f"[daemon] recovering {task['task_id']} stage={task['stage']}"
        f" action={action}",
        flush=True,
    )
    if action == "requeue":
        store.requeue_task(
            task["task_id"], stage=verdict.get("stage", task["stage"]),
            tail=task["state"] in ("blocked", "unknown"),
        )
    elif action == "failed":
        store.set_failed(
            task["task_id"], verdict.get("reason", "retry_budget_exhausted"), verdict.get("detail")
        )
    elif action == "blocked":
        store.set_blocked(
            task["task_id"], verdict.get("reason", "unknown"), verdict.get("detail")
        )
    elif action == "unknown":
        store.set_unknown(
            task["task_id"], verdict.get("reason", "unknown"), verdict.get("detail")
        )


def _finish_pending_stops(store: TaskStore, tasks: list[dict[str, Any]]) -> None:
    """Stop requests on tasks whose worker is gone: the daemon finishes them."""
    for task in tasks:
        if delegation.pending_stop_action(task) is None:
            continue
        if task["state"] == "running" and process_alive(
            task.get("worker_pid"), task.get("worker_started_at")
        ):
            continue  # the live worker observes and finishes the request itself
        try:
            delegation.execute_stop(store, task["task_id"], delegation.pending_stop_action(task))
        except SnowError as err:
            print(
                f"[daemon] stop finish failed for {task['task_id']}: {err.code}",
                flush=True,
            )


def _recover_dead_workers(store: TaskStore) -> None:
    running = store.running_tasks()
    _finish_pending_stops(store, running)
    for task in running:
        task = store.find_task(task["task_id"])
        if not task or task["state"] != "running" or delegation.pending_stop_action(task):
            continue
        if process_alive(task.get("worker_pid"), task.get("worker_started_at")):
            continue
        store.cleanup_socket(task["task_id"])
        _apply_recovery(store, task, delegation.verify_task(task, store=store))
    review = store.review_tasks()
    _finish_pending_stops(store, review)
    for task in review:
        # The snapshot may be stale after a stop finished; re-read and skip
        # tasks that left the review states meanwhile.
        current = store.find_task(task["task_id"])
        if current is None or current["state"] not in ("blocked", "unknown"):
            continue
        task = current
        reason = task.get("blocked_reason")
        if delegation.pending_stop_action(task) is not None:
            continue  # already attempted this tick by the stop-finish pass
        if reason in ("agent_processes_alive", "worktree_not_clean"):
            # Transient blocks the daemon rechecks itself: once the process
            # group is gone the task continues, once every managed worktree is
            # clean the same task retries preflight. Never resets or cleans.
            _apply_recovery(store, task, delegation.verify_task(task, store=store))
            continue


def _schedule(store: TaskStore, spawned: dict[str, tuple[int, float]]) -> None:
    import time as _time

    for task in store.queued_tasks(due_only=True):
        if delegation.blocking_task(store, task) is not None:
            continue  # the project FIFO is held by an earlier task
        record = spawned.get(task["task_id"])
        if record is not None:
            pid, at = record
            if process_alive(pid) or (_time.monotonic() - at) < 5.0:
                continue  # a worker for this task was just started
        pid = _spawn_worker(store, task)
        spawned[task["task_id"]] = (pid, _time.monotonic())


def run_loop() -> int:
    store = TaskStore()
    store.init()
    lock_fd = _hold_instance_lock(store)
    if lock_fd is None:
        return 3  # another daemon holds the instance lock
    try:
        task_archive.maintain_retention(store)
    except Exception:  # noqa: BLE001 - maintenance must never block scheduling
        pass
    _job_hook("recover")  # reap runs whose worker died while the daemon was down
    from ..core.util import process_start_time

    pid_payload: dict[str, Any] = {
        "pid": os.getpid(),
        "started_at": process_start_time(os.getpid()) or "",
    }
    pid_file = store.base_dir / "daemon.pid"
    stop_file = store.base_dir / "daemon.stop"
    if pp.WINDOWS:
        stop_file.unlink(missing_ok=True)
    pid_file.write_text(json.dumps(pid_payload) + "\n", encoding="utf-8")
    fs.chmod_private(pid_file, 0o600)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    spawned: dict[str, tuple[int, float]] = {}
    try:
        while not _STOP["requested"]:
            try:
                _reap_children()
                _recover_dead_workers(store)
                _schedule(store, spawned)
                task_archive.maintain_retention(store)
                _job_hook("tick")
            except Exception:  # noqa: BLE001 - the scheduler loop must survive
                pass  # transient failures; the next tick retries
            if not pp.WINDOWS:
                time.sleep(TICK_S)
                continue
            deadline = time.monotonic() + TICK_S
            while True:
                try:
                    if stop_file.read_text(encoding="ascii") == str(os.getpid()):
                        _STOP["requested"] = True
                        stop_file.unlink(missing_ok=True)
                        break
                except (OSError, UnicodeError):
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.25, remaining))
    finally:
        try:
            pid_file.unlink()
        except OSError:
            pass
        try:
            unlock_fd(lock_fd)
            os.close(lock_fd)
        except OSError:
            pass
    return 0


def main(argv: list[str]) -> int:
    args = list(argv[1:])
    if args == ["--run"]:
        return run_loop()
    print(
        "usage: python -m snow_agent.runtime.daemon --run",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
