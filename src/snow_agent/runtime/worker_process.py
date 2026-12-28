"""Task-worker file locks and observation of adopted process groups."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from ..core import agent_adapters, task_locks
from ..core import platform_proc as pp
from ..core.task_policy import env_float
from ..core.task_store import TaskStore
from ..core.util import group_alive

POLL_S = env_float("SNOW_WORKER_POLL_S", 0.5)


class _Locks:
    """OS file locks held by the worker for the whole task duration.

    Lock files live with the workspace (see :mod:`snow_agent.core.task_locks`)
    so two configuration directories driving one checkout contend on the same
    file; the config-directory file of releases without workspace locks is
    taken alongside. On contention ``contention`` records the contended lock
    and the holder identity read from it, so the task can explain who
    occupies the workspace.
    """

    def __init__(self, store: TaskStore, task_id: str | None = None) -> None:
        self._store = store
        self._task_id = task_id
        self._fds: list[int] = []
        self._held: set[tuple[str, str]] = set()
        self._holder: dict[str, Any] | None = None
        self.contention: dict[str, Any] | None = None

    def acquire(self, kind: str, key: str) -> bool:
        if (kind, key) in self._held:
            # flock on a second fd of the same file would conflict with our
            # own first lock even inside one process; treat it as held.
            return True
        self.contention = None
        if self._holder is None:
            self._holder = task_locks.holder_for(self._store.base_dir, self._task_id)
        fds, contention = task_locks.acquire_lock(
            kind, key, self._holder, legacy_dir=self._store.locks_dir
        )
        if contention is not None:
            self.contention = {
                "kind": kind,
                "key": key,
                "path": str(contention["path"]),
                "holder": contention["holder"],
            }
            return False
        self._fds.extend(fds)
        self._held.add((kind, key))
        return True

    def release(self) -> None:
        task_locks.release_fds(self._fds)
        self._fds = []
        self._held.clear()
        self.contention = None


class AdoptedAgentProcess(agent_adapters.AgentProcess):
    """A still-running agent round adopted after a worker crash.

    The adapter spawns the agent with ``start_new_session`` so the recorded
    agent pid doubles as the process group id; an adopting worker can observe
    and stop the round without owning the original Popen handle. The stop
    ladder comes from the task's adapter (Antigravity wants SIGINT first).
    """

    steer_socket: Path | None = None

    def steer(self, text: str) -> bool:
        from ..core.agent_steer import send

        return self.steer_socket is not None and send(self.steer_socket, text)

    def __init__(self, pgid: int, stop_sequence: tuple[tuple[int, float], ...]) -> None:
        super().__init__()
        self._pgid = pgid
        self._started = pp.windows_start_time(pgid) if pp.WINDOWS else None
        self._stop_sequence = stop_sequence

    @property
    def pid(self) -> int | None:
        return self._pgid

    @property
    def pgid(self) -> int | None:
        return self._pgid

    def poll(self) -> int | None:
        return None if group_alive(self._pgid) else 0

    def wait(self, timeout: float | None = None) -> int | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if not group_alive(self._pgid):
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(POLL_S)

    def group_alive(self) -> bool:
        return group_alive(self._pgid)

    def stop(self, *, grace_s: float = 10.0) -> None:
        if pp.WINDOWS:
            pp.stop_verified_tree(self._pgid, self._started)
            return
        for sig, wait_s in self._stop_sequence:
            try:
                os.killpg(self._pgid, sig)
            except (ProcessLookupError, PermissionError):
                return
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if not group_alive(self._pgid):
                    return
                time.sleep(0.2)
