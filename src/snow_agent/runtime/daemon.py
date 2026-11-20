"""Task daemon: single-instance scheduler for the delegation queue.

The daemon owns no task truth - SQLite does. Each tick it re-verifies tasks
whose worker died, rechecks transient blocks (``agent_processes_alive`` and
``worktree_not_clean``), then spawns one worker process per eligible queued
task (workers enforce the project FIFO and repository locks themselves at
claim time). A dirty worktree stays blocked and is not cleaned; once it is
clean the same task is requeued at preflight. Stopping the daemon stops
scheduling only; running workers keep their locks and finish their rounds.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..core import delegation
from ..core.errors import SnowError
from ..core.task_store import TaskStore
from ..core.util import process_alive

TICK_S = 1.0
START_TIMEOUT_S = 15.0

_STOP = {"requested": False}


def _lock_path(store: TaskStore) -> Path:
    return store.base_dir / "daemon.lock"


class DaemonControl:
    """Client-side operations shared by the CLI (start/stop/status)."""

    def __init__(self, store: TaskStore | None = None) -> None:
        self.store = store or TaskStore()

    def _read_pid_file(self) -> dict[str, Any] | None:
        path = self.store.base_dir / "daemon.pid"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def running_pid(self) -> int | None:
        data = self._read_pid_file()
        if data is None:
            return None
        pid = data.get("pid")
        if not isinstance(pid, int):
            return None
        if not process_alive(pid, data.get("started_at")):
            return None
        return pid

    def is_running(self) -> bool:
        return self.running_pid() is not None

    def status(self) -> dict[str, Any]:
        pid = self.running_pid()
        counts = dict.fromkeys(
            ("queued", "running", "blocked", "unknown", "completed", "cancelled"), 0
        )
        active: list[dict[str, Any]] = []
        try:
            self.store.init()
            for task in self.store.list_tasks():
                counts[task["state"]] = counts.get(task["state"], 0) + 1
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
        }
        if pid is None:
            status["next_steps"] = ["Run 'snow-agent daemon start' to begin scheduling."]
        return status

    def start(self) -> dict[str, Any]:
        existing = self.running_pid()
        if existing is not None:
            return {"started": False, "already_running": True, "pid": existing}
        self.store.ensure_layout()
        log_path = self.store.logs_dir / "daemon.log"
        log = open(log_path, "ab", buffering=0)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass
        try:
            subprocess.Popen(
                [sys.executable, "-m", "snow_agent.runtime.daemon", "--run"],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                cwd="/",
            )
        finally:
            log.close()
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            pid = self.running_pid()
            if pid is not None:
                return {"started": True, "already_running": False, "pid": pid}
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


def _request_stop(signum, frame) -> None:  # noqa: ARG001
    _STOP["requested"] = True


def _hold_instance_lock(store: TaskStore):
    """Acquire the single-instance lock; returns the held fd or None."""
    store.ensure_layout()
    fd = os.open(_lock_path(store), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _spawn_worker(store: TaskStore, task: dict[str, Any]) -> int:
    log_path = store.logs_dir / f"worker-{task['task_id']}.log"
    log = open(log_path, "ab", buffering=0)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "snow_agent.runtime.worker", task["task_id"]],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd="/",
        )
    finally:
        log.close()
    return proc.pid


def _reap_children() -> None:
    """Reap finished worker children so liveness checks see them as gone."""
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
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
        store.requeue_task(task["task_id"], stage=verdict.get("stage", task["stage"]))
        if task.get("blocked_reason") == "worktree_not_clean":
            store.update_task(
                task["task_id"], blocked_reason=None, blocked_detail=None
            )
    elif action == "blocked":
        store.set_blocked(
            task["task_id"], verdict.get("reason", "unknown"), verdict.get("detail")
        )
    elif action == "unknown":
        store.set_unknown(
            task["task_id"], verdict.get("reason", "unknown"), verdict.get("detail")
        )


def _recover_dead_workers(store: TaskStore) -> None:
    for task in store.running_tasks():
        if process_alive(task.get("worker_pid"), task.get("worker_started_at")):
            continue
        _apply_recovery(store, task, delegation.verify_task(task, store=store))
    # Transient blocks the daemon rechecks itself:
    # - agent_processes_alive: once the group is gone, continue (e.g. committed → finalize)
    # - worktree_not_clean: once every managed worktree is clean, retry preflight.
    #   An explicit cancel is left for `task resume` and is not auto-continued.
    # Neither path resets, cleans, or stashes the workspace.
    for task in store.blocked_tasks():
        reason = task.get("blocked_reason")
        if reason == "worktree_not_clean" and task.get("cancel_requested"):
            continue
        if reason not in ("agent_processes_alive", "worktree_not_clean"):
            continue
        _apply_recovery(store, task, delegation.verify_task(task, store=store))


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
    from ..core.util import process_start_time

    pid_file = store.base_dir / "daemon.pid"
    pid_file.write_text(
        json.dumps(
            {"pid": os.getpid(), "started_at": process_start_time(os.getpid()) or ""}
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(pid_file, 0o600)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    spawned: dict[str, tuple[int, float]] = {}
    try:
        while not _STOP["requested"]:
            try:
                _reap_children()
                _recover_dead_workers(store)
                _schedule(store, spawned)
            except Exception:  # noqa: BLE001 - the scheduler loop must survive
                pass  # transient failures; the next tick retries
            time.sleep(TICK_S)
    finally:
        try:
            pid_file.unlink()
        except OSError:
            pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "--run":
        return run_loop()
    print("usage: python -m snow_agent.runtime.daemon --run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
