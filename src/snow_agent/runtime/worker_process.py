"""Task-worker file locks and observation of adopted process groups."""

from __future__ import annotations

import fcntl
import hashlib
import os
import time
from pathlib import Path

from ..core import agent_adapters
from ..core.task_policy import env_float
from ..core.task_store import TaskStore
from ..core.util import group_alive

POLL_S = env_float("SNOW_WORKER_POLL_S", 0.5)


class _Locks:
    """OS file locks held by the worker for the whole task duration."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store
        self._fds: list[int] = []
        self._held: set[tuple[str, str]] = set()

    @staticmethod
    def _lock_path(directory: Path, kind: str, key: str) -> Path:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
        return directory / f"{kind}-{digest}.lock"

    def acquire(self, kind: str, key: str) -> bool:
        if (kind, key) in self._held:
            # flock on a second fd of the same file would conflict with our
            # own first lock even inside one process; treat it as held.
            return True
        path = self._lock_path(self._store.locks_dir, kind, key)
        self._store.locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fds.append(fd)
        self._held.add((kind, key))
        return True

    def release(self) -> None:
        while self._fds:
            fd = self._fds.pop()
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        self._held.clear()


class AdoptedAgentProcess(agent_adapters.AgentProcess):
    """A still-running agent round adopted after a worker crash.

    The adapter spawns the agent with ``start_new_session`` so the recorded
    agent pid doubles as the process group id; an adopting worker can observe
    and stop the round without owning the original Popen handle. The stop
    ladder comes from the task's adapter (Antigravity wants SIGINT first).
    """

    def __init__(self, pgid: int, stop_sequence: tuple[tuple[int, float], ...]) -> None:
        super().__init__()
        self._pgid = pgid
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
