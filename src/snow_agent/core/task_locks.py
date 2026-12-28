"""Workspace-scoped task locks shared by every configuration directory.

Repository and project locks must serialize work on one checkout no matter
which snow-agent configuration directory submitted the tasks, so the lock
files live with the workspace instead of the config directory:

- repository locks (kind ``repo``) sit inside the repository's git common
  dir (``<common-dir>/snow-agent/locks/``), invisible to ``git status`` and
  shared by every worktree of that repository;
- project locks (kind ``proj``) sit in the enclosing repository's common
  dir too; a directory outside any git worktree, or a workspace whose git
  dir cannot be created or written, falls back to a machine-level location
  keyed by the resolved path (``~/.snow-agent-locks``).

Every holder writes its identity (config directory, daemon pid, task id)
into the lock file after acquiring it. A losing worker or a probe reads
that identity to explain who holds the workspace — the other side sees a
structured ``workspace_occupied`` note instead of a silent wait.

Releases without workspace locks kept their files under ``locks/`` inside
their own configuration directory. That file is still taken alongside the
workspace one, so a worker or stop flow of such a release keeps excluding
newer code in the same configuration directory. An old release serving
another configuration directory knows nothing of the workspace lock: work
is serialized across directories only once both sides run this build.

All acquisitions are non-blocking; contention is reported, never waited on.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .daemon_state import running_pid
from .platform_fs import same_path
from .platform_locks import (
    clear_locked_payload,
    lock_fd,
    open_lock,
    unlock_fd,
    write_locked_payload,
)
from .task_git import enclosing_repo_identity
from .task_store import ACTIVE_STATES, TaskStore

GIT_LOCK_PARENT = "snow-agent"
GIT_LOCK_DIRNAME = "locks"
MACHINE_LOCKS_DIRNAME = ".snow-agent-locks"
MACHINE_LOCK_DIR_ENV = "SNOW_AGENT_MACHINE_LOCK_DIR"
# Set on a queued task whose workspace lock is held by another config dir.
WORKSPACE_OCCUPIED_REASON = "workspace_occupied"
HOLDER_KEYS = ("config_dir", "daemon_pid", "task_id")


def _digest(key: str) -> str:
    return hashlib.sha1(os.path.normcase(key).encode("utf-8")).hexdigest()[:20]


def machine_locks_root() -> Path:
    """Machine-level lock location shared by all config directories of this user."""
    env_dir = os.environ.get(MACHINE_LOCK_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    return Path.home() / MACHINE_LOCKS_DIRNAME


def primary_lock_path(kind: str, key: str) -> Path:
    """The workspace lock file for ``kind``/``key``.

    ``repo`` keys are git common dirs, so the anchor is the key itself. A
    ``proj`` key anchors at its enclosing repository's common dir; outside
    git the primary location already is the machine fallback.
    """
    anchor: Path | None
    if kind == "repo":
        anchor = Path(key)
    else:
        identity = enclosing_repo_identity(Path(key))
        anchor = Path(identity[1]) if identity else None
    if anchor is None:
        return fallback_lock_path(kind, key)
    return anchor / GIT_LOCK_PARENT / GIT_LOCK_DIRNAME / f"{kind}-{_digest(key)}.lock"


def fallback_lock_path(kind: str, key: str) -> Path:
    """The machine-level lock file used when the workspace location is unusable."""
    return machine_locks_root() / f"{kind}-{_digest(key)}.lock"


def legacy_lock_path(kind: str, key: str, legacy_dir: Path) -> Path:
    """The pre-workspace-lock file under a config directory's ``locks/``."""
    return Path(legacy_dir) / f"{kind}-{_digest(key)}.lock"


# ---- holder identity ------------------------------------------------------------


def holder_for(base_dir: Path, task_id: str | None) -> dict[str, Any]:
    """The identity this process writes into the lock files it acquires."""
    return {
        "config_dir": str(base_dir),
        "daemon_pid": running_pid(Path(base_dir)),
        "task_id": task_id,
    }


def holder_public_view(holder: dict[str, Any] | None) -> dict[str, Any]:
    """The shareable holder identity: config directory, daemon pid, task id."""
    source = holder or {}
    return {key: source.get(key) for key in HOLDER_KEYS}


def holder_is_foreign(holder: dict[str, Any] | None, own_base_dir: Path) -> bool:
    """True when the holder provably belongs to another configuration directory.

    An unreadable or anonymous holder (a release that wrote no identity) is
    never claimed to be foreign.
    """
    config_dir = (holder or {}).get("config_dir")
    if not isinstance(config_dir, str) or not config_dir:
        return False
    return not same_path(config_dir, own_base_dir)


def holder_summary(holder: dict[str, Any] | None) -> str:
    """One-line holder description for notes and next-step hints."""
    view = holder_public_view(holder)
    parts = [str(view.get("config_dir") or "unknown config directory")]
    if view.get("daemon_pid") is not None:
        parts.append(f"daemon pid {view['daemon_pid']}")
    if view.get("task_id"):
        parts.append(f"task {view['task_id']}")
    return ", ".join(parts)


def write_holder(fd: int, holder: dict[str, Any]) -> None:
    """Record the holder identity in the lock file; purely advisory."""
    try:
        payload = json.dumps(holder, ensure_ascii=False).encode("utf-8")
        write_locked_payload(fd, payload)
    except OSError:
        pass


def read_holder(path: Path) -> dict[str, Any] | None:
    """The holder identity found in a lock file, or ``None``."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def foreign_occupancy(
    lock_path: Path,
    workspace: str | None,
    holder: dict[str, Any] | None,
    own_base_dir: Path,
) -> dict[str, Any] | None:
    """``{workspace, lock_path, holder}`` when ``holder`` is from another config dir."""
    if not holder_is_foreign(holder, own_base_dir):
        return None
    return {
        "workspace": workspace,
        "lock_path": str(lock_path),
        "holder": holder_public_view(holder),
    }


# ---- acquiring ------------------------------------------------------------------


def _flock_one(path: Path, holder: dict[str, Any] | None) -> int | None:
    """Create and flock one lock file; ``None`` when another process holds it.

    Raises the OSError when the location cannot be created or opened (the
    caller decides whether a fallback location applies).
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = open_lock(path)
    try:
        if not lock_fd(fd, blocking=False):
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    if holder is not None:
        write_holder(fd, holder)
    return fd


def release_fds(fds: list[int]) -> None:
    """Unlock and close held lock fds, clearing their holder identity."""
    for fd in reversed(fds):
        try:
            clear_locked_payload(fd)
        except OSError:
            pass
        try:
            unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def acquire_lock(
    kind: str,
    key: str,
    holder: dict[str, Any] | None,
    *,
    legacy_dir: Path | None = None,
) -> tuple[list[int], dict[str, Any] | None]:
    """Hold every lock file for ``kind``/``key``; return ``(fds, contention)``.

    One workspace location is taken: the shared file inside the git common
    dir, or the machine-level fallback when that location cannot be created
    or opened. The legacy config-directory file is taken alongside when
    given. On contention the already-taken files are released and the
    contention is returned as ``{"path", "holder"}`` with the identity read
    from the contended file. When neither workspace location is usable the
    OSError is raised even if the legacy file is free: that file alone is
    not shared between configuration directories and must never pass for
    the workspace lock.
    """
    fds: list[int] = []
    unreachable: OSError | None = None
    for path in dict.fromkeys((primary_lock_path(kind, key), fallback_lock_path(kind, key))):
        try:
            fd = _flock_one(path, holder)
        except OSError as err:
            unreachable = err
            continue
        if fd is None:
            release_fds(fds)
            return [], {"path": path, "holder": read_holder(path)}
        fds.append(fd)
        break
    if not fds:
        assert unreachable is not None  # every candidate raised
        raise unreachable
    if legacy_dir is not None:
        path = legacy_lock_path(kind, key, legacy_dir)
        try:
            fd = _flock_one(path, holder)
        except OSError:
            release_fds(fds)
            raise
        if fd is None:
            release_fds(fds)
            return [], {"path": path, "holder": read_holder(path)}
        fds.append(fd)
    return fds, None


# ---- probing --------------------------------------------------------------------


def probe_holder(path: Path) -> dict[str, Any] | None:
    """The identity in a held lock file at ``path``; ``None`` when there is none.

    ``None`` covers a free lock, a missing file and a lock held by a release
    that wrote no identity. Read-only: never creates lock files or
    directories. A lock attempt that fails for reasons other than contention
    (for example an exclusive lock refused on a read-only descriptor)
    reports nothing instead of guessing.
    """
    fd: int | None = None
    for flags in (os.O_RDWR, os.O_RDONLY):
        try:
            fd = open_lock(path, flags)
            break
        except OSError:
            continue
    if fd is None:
        return None
    try:
        try:
            if not lock_fd(fd, blocking=False):
                return read_holder(path)
        except OSError:
            return None
        unlock_fd(fd)
        return None
    finally:
        os.close(fd)


def held_holder(
    kind: str, key: str, *, legacy_dir: Path | None = None
) -> tuple[Path, dict[str, Any]] | None:
    """The first held lock location for ``kind``/``key`` that names its holder."""
    candidates = list(dict.fromkeys((primary_lock_path(kind, key), fallback_lock_path(kind, key))))
    if legacy_dir is not None:
        candidates.append(legacy_lock_path(kind, key, legacy_dir))
    for path in candidates:
        holder = probe_holder(path)
        if holder is not None:
            return path, holder
    return None


def occupied_workspaces(store: TaskStore) -> list[dict[str, Any]]:
    """Active tasks' workspaces currently held by another config directory.

    Probes the project and repository locks of every queue-holding task in
    ``store``. One entry per workspace groups the task ids waiting for it
    and names the foreign holder. Holders of this config directory are not
    reported: the local queue views already explain them.
    """
    own_dir = store.base_dir
    entries: dict[str, dict[str, Any]] = {}
    probed: dict[tuple[str, str], tuple[Path, dict[str, Any]] | None] = {}
    for task in store.list_tasks():
        if task["state"] not in ACTIVE_STATES:
            continue
        keys = [("proj", task["project_key"])]
        keys += [("repo", repo["common_dir"]) for repo in store.repos_for(task["task_id"])]
        for kind, key in keys:
            if (kind, key) not in probed:
                probed[(kind, key)] = held_holder(kind, key, legacy_dir=store.locks_dir)
            found = probed[(kind, key)]
            if found is None:
                continue
            occupancy = foreign_occupancy(found[0], task["project_key"], found[1], own_dir)
            if occupancy is None:
                continue
            entry = entries.setdefault(
                task["project_key"],
                {"workspace": task["project_key"], "holder": occupancy["holder"], "task_ids": []},
            )
            if task["task_id"] not in entry["task_ids"]:
                entry["task_ids"].append(task["task_id"])
            break
    return list(entries.values())
