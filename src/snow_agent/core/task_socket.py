"""Deterministic local endpoints for task evidence reports."""

from __future__ import annotations

import hashlib
import os
import stat
from contextlib import suppress
from pathlib import Path

from . import platform_ipc as ipc
from .errors import SnowError
from .platform_fs import is_symlink_or_junction

# macOS sun_path includes the terminating NUL. Use the same bound on Linux.
PATH_LIMIT = 104
# TMPDIR may itself be long and can differ across workers and restarts.
_SHORT_ROOT = ipc.run_root() / "tasks" if ipc.WINDOWS else Path(f"/tmp/snow-agent-{os.geteuid()}")
PATH_REMEDY = (
    "Restart the daemon with SNOW_AGENT_CONFIG_DIR pointing to the same"
    " configuration directory through a shorter absolute path."
)


def steer_path(attempt_id: str) -> Path:
    return _SHORT_ROOT / f"steer-{attempt_id}.sock"


def socket_path(task_dir: Path) -> Path:
    legacy = task_dir.absolute() / "task.sock"
    if ipc.WINDOWS or len(os.fsencode(legacy)) < PATH_LIMIT:
        return legacy
    # Include the deployment in the name, even if two stores share a task id.
    identity = task_dir.parent.resolve() / task_dir.name
    digest = hashlib.sha256(os.fsencode(identity)).hexdigest()
    return _SHORT_ROOT / f"{digest}.sock"


def path_error(path: Path, config_dir: Path | None) -> SnowError:
    config = str(config_dir) if config_dir is not None else str(path.parent)
    return SnowError(
        "ipc_socket_path_too_long",
        f"The task socket for configuration directory {config!r} exceeds the Unix path limit.",
        next_steps=(PATH_REMEDY,),
        details={"config_dir": config, "socket_path_bytes": len(os.fsencode(path))},
    )


def _check_private_directory(directory: Path) -> None:
    # Never follow a pre-planted symlink or trust another user's directory in /tmp.
    if ipc.WINDOWS:
        if not directory.is_dir() or is_symlink_or_junction(directory):
            raise SnowError("ipc_socket_dir_unsafe", "Unsafe local task endpoint directory.")
        return
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise SnowError(
            "ipc_socket_dir_unsafe",
            f"Task socket directory {str(directory)!r} must be a private directory"
            " owned by the current user with mode 0700.",
            next_steps=("Check the directory owner, type and permissions before resuming.",),
        )


def prepare(path: Path, config_dir: Path | None, *, replace: bool = True) -> None:
    if not ipc.WINDOWS and len(os.fsencode(path)) >= PATH_LIMIT:
        raise path_error(path, config_dir)
    if path.parent == _SHORT_ROOT:
        with suppress(FileExistsError):
            path.parent.mkdir(mode=0o700, parents=ipc.WINDOWS)
        _check_private_directory(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The worker owns the task lock. A previous worker may have died after bind.
    if replace:
        ipc.cleanup(path)


def cleanup(path: Path) -> None:
    """Best effort on shutdown, crash recovery and removal of the task layout."""
    try:
        if path.parent == _SHORT_ROOT:
            _check_private_directory(path.parent)
        ipc.cleanup(path)
    except (OSError, SnowError):
        pass
