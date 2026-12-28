"""Process and kernel ownership of an interactive session."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from .agent_session_codec import validate_session_id
from .config import resolve_config_dir
from .errors import SnowError
from .platform_locks import lock_fd, open_lock, unlock_fd, write_locked_payload
from .util import process_start_time

LOCK_DIRNAME = "session_locks"
_IN_PROCESS_LOCK = threading.Lock()
_IN_PROCESS_HELD: set[str] = set()

# ---- exclusive session lock -----------------------------------------------------


def _lock_path(base_dir: Path, session_id: str) -> Path:
    return base_dir / LOCK_DIRNAME / f"{validate_session_id(session_id)}.lock"


def _read_holder(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _in_use_error(session_id: str, holder: dict[str, Any]) -> SnowError:
    pid = holder.get("pid")
    mode = holder.get("mode")
    who = f" (pid {pid}, mode {mode})" if pid else ""
    return SnowError(
        "session_in_use",
        f"The built-in agent session {session_id} is held by another"
        f" running process{who}.",
        next_steps=(
            "Close the other agent session before resuming or deleting it, or"
            " start a new session.",
            "Run 'snow-agent agent sessions list' to see saved sessions.",
        ),
        details={
            "session_id": session_id,
            "holder_pid": pid if isinstance(pid, int) else None,
            "holder_mode": mode if isinstance(mode, str) else None,
        },
    )


class SessionLock:
    """A non-blocking exclusive flock over one session's lock file.

    ``acquire`` is deliberately non-blocking: a held session surfaces as
    ``session_in_use`` immediately with the recorded holder metadata. The
    inode re-check closes the classic unlink race (a concurrent
    ``sessions delete`` removing the lock file between ``open`` and
    ``flock``), and a crashed holder's lock disappears with its process
    because the kernel closes every descriptor at exit.
    """

    def __init__(self, session_id: str, *, base_dir: Path | str | None = None) -> None:
        self.session_id = validate_session_id(session_id)
        self.base_dir = Path(resolve_config_dir(base_dir))
        self.path = _lock_path(self.base_dir, self.session_id)
        self._fd: int | None = None
        self._held_key: str | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, *, mode: str) -> SessionLock:
        """Take the exclusive lock or raise ``session_in_use``."""
        with _IN_PROCESS_LOCK:
            key = fs.path_key(self.path)
            if key in _IN_PROCESS_HELD or self._fd is not None:
                raise _in_use_error(
                    self.session_id, {"pid": os.getpid(), "mode": "this process"}
                )
            for _attempt in (1, 2):
                fd = self._try_flock(mode)
                if fd is not None:
                    self._fd = fd
                    self._held_key = key
                    _IN_PROCESS_HELD.add(key)
                    return self
            # Two rounds of open/flock/inode mismatches: someone is racing
            # deletions on this session; refuse rather than double-lock.
            raise _in_use_error(self.session_id, {})

    def _try_flock(self, mode: str) -> int | None:
        """One open -> flock -> inode-check round; ``None`` means retry."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = open_lock(self.path)
        try:
            if not lock_fd(fd, blocking=False):
                holder = _read_holder(self.path)
                raise _in_use_error(self.session_id, holder) from None
            try:
                same_inode = os.fstat(fd).st_ino == os.stat(self.path).st_ino
            except FileNotFoundError:
                same_inode = False
            if not same_inode:
                # The file we locked was replaced or removed between open and
                # flock; drop this descriptor and start over on the real file.
                unlock_fd(fd)
                os.close(fd)
                return None
            fs.chmod_private(fd, 0o600)
            record = {
                "pid": os.getpid(),
                "started_at": process_start_time(os.getpid()),
                "mode": mode,
                "acquired_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            write_locked_payload(fd, json.dumps(record).encode("utf-8"))
            os.fsync(fd)
            return fd
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        """Idempotent unlock; also forget the in-process registration."""
        with _IN_PROCESS_LOCK:
            fd, self._fd = self._fd, None
            held_key, self._held_key = self._held_key, None
            if fd is not None and held_key is not None:
                _IN_PROCESS_HELD.discard(held_key)
        if fd is None:
            return
        try:
            unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> SessionLock:
        if self._fd is None:
            raise SnowError(
                "session_in_use",
                "The session lock was not acquired; call acquire(mode=...) first.",
            )
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def is_session_locked(session_id: str, *, base_dir: Path | str | None = None) -> bool:
    """Read-only occupancy probe for listings and the session picker."""
    path = _lock_path(Path(resolve_config_dir(base_dir)), session_id)
    if fs.path_key(path) in _IN_PROCESS_HELD:
        return True
    if not path.exists():
        return False
    try:
        fd = open_lock(path, os.O_RDWR)
    except OSError:
        return False
    try:
        if not lock_fd(fd, blocking=False):
            return True
        # Acquired: nobody else holds it. Unlock immediately, touching nothing.
        try:
            unlock_fd(fd)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)
