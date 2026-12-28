"""Locking and atomic private writes for user YAML configuration."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import platform_fs as fs
from .platform_locks import (
    lock_fd,
    open_lock,
    unlock_fd,
)


@contextmanager
def locked_yaml(path: Path, lock_name: str):
    """Serialise configuration writes across processes with flock."""
    fd = open_lock(path.parent / lock_name)
    try:
        lock_fd(fd)
        yield
    finally:
        unlock_fd(fd)
        os.close(fd)


def atomic_write_yaml(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        fs.chmod_private(tmp_name, 0o600)
        os.replace(tmp_name, path)
        fs.sync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
