"""File primitives for byte-indexed stores and private configuration."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import tempfile
import time
from pathlib import Path


def open_binary_flags(flags: int, *, nofollow: bool = False, nonblock: bool = False) -> int:
    if nofollow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    if nonblock:
        flags |= getattr(os, "O_NONBLOCK", 0)
    return flags | getattr(os, "O_BINARY", 0)


def is_symlink_or_junction(path: Path) -> bool:
    if os.name != "nt":
        return path.is_symlink()
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def open_regular(path: Path | str, flags: int, mode: int = 0o600) -> int:
    if os.name == "nt" and is_symlink_or_junction(Path(path)):
        raise OSError(errno.ELOOP, "Unexpected reparse point", path)
    return os.open(path, open_binary_flags(flags, nofollow=True, nonblock=True), mode)


def stage_workspace_write(directory: Path, *, creating: bool) -> tuple[int, Path]:
    """Stage a new POSIX file with the directory's defaults and process umask."""
    prefix = ".snow-write-"
    if os.name == "nt" or not creating:
        fd, name = tempfile.mkstemp(dir=directory, prefix=prefix)
        return fd, Path(name)
    path = directory / (prefix + secrets.token_hex(16))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    return fd, path


def sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def chmod_private(target: Path | str | int, mode: int) -> None:
    if os.name != "nt":
        if isinstance(target, int):
            os.fchmod(target, mode)
        else:
            os.chmod(target, mode)


def atomic_link_or_replace(src: Path | str, dst: Path) -> None:
    """Publish once. Windows rename fails atomically if another writer won."""
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError:
        if os.name != "nt":
            raise
        os.rename(src, dst)


def path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(path))


def same_path(a: Path | str, b: Path | str) -> bool:
    return path_key(a) == path_key(b)


def unlink_lock(path: Path) -> None:
    for delay in (0.01, 0.03, 0.06):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if os.name != "nt":
                raise
            time.sleep(delay)
