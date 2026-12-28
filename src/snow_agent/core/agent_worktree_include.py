"""Bounded ``.worktreeinclude`` copying for newly created agent git worktrees.

When ``<origin_repo_root>/.worktreeinclude`` exists as a regular non-symlink
file, this helper copies matching git-ignored regular files from the origin
checkout into a freshly created worktree using gitignore(5) pattern semantics,
while skipping symlinks, escaping paths, and oversized or excess files.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path

from . import platform_fs as fs
from .agent_ignore import IgnoreFile
from .agent_ignore import _parse as _parse_gitignore

WORKTREE_INCLUDE_FILENAME = ".worktreeinclude"

MAX_INCLUDE_RULES_BYTES = 64 * 1024
MAX_INCLUDE_FILE_BYTES = 5 * 1024 * 1024
MAX_INCLUDE_FILES = 200
MAX_INCLUDE_TOTAL_BYTES = 50 * 1024 * 1024
MAX_INCLUDE_SCAN_ENTRIES = 10_000


def _matches_include(include_rules: IgnoreFile, parts: tuple[str, ...]) -> bool:
    included = False
    for depth in range(1, len(parts)):
        verdict = include_rules.match(parts[:depth], is_dir=True)
        if verdict is not None:
            included = verdict
    verdict = include_rules.match(parts, is_dir=False)
    return included if verdict is None else verdict


def _dir_might_match(
    include_rules: IgnoreFile, dir_parts: tuple[str, ...], raw_lines: tuple[str, ...]
) -> bool:
    if include_rules.match(dir_parts, is_dir=True):
        return True
    first, prefix = dir_parts[0], "/".join(dir_parts) + "/"
    for line in raw_lines:
        if line.startswith("!"):
            continue
        cleaned = line.rstrip("/")
        if "/" not in cleaned:
            return True
        anchored = cleaned.lstrip("/")
        head = anchored.split("/", 1)[0]
        if (
            anchored.startswith("**")
            or any(ch in head for ch in "*?[{")
            or head == first
            or anchored.startswith(prefix)
            or prefix.startswith(anchored + "/")
        ):
            return True
    return False


def _unsafe_path(root: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = root
    for index, part in enumerate(rel_parts):
        cur = cur / part
        if fs.is_symlink_or_junction(cur) or (
            index < len(rel_parts) - 1 and cur.exists() and not cur.is_dir()
        ):
            return True
    return False


def _ignored_files(
    origin: Path, entries: bytes, rules: IgnoreFile, raw_lines: tuple[str, ...],
) -> Iterator[tuple[str, ...]]:
    """Expand only plausible ignored directories, yielding files in stable order."""
    for raw in entries.split(b"\0"):
        if not raw:
            continue
        entry = raw.decode("utf-8", errors="surrogateescape")
        parts = tuple(entry.rstrip("/").split("/"))
        if not all(parts) or any(os.path.normcase(p) == ".git" for p in parts) or ".." in parts:
            continue
        if not entry.endswith("/"):
            yield parts
        elif _dir_might_match(rules, parts, raw_lines) and not _unsafe_path(origin, parts):
            for directory, dirs, files in os.walk(origin.joinpath(*parts), followlinks=False):
                cur = Path(directory)
                dirs[:] = sorted(
                    d for d in dirs
                    if os.path.normcase(d) != ".git" and not fs.is_symlink_or_junction(cur / d)
                )
                for name in sorted(files):
                    if os.path.normcase(name) != ".git":
                        yield (cur / name).relative_to(origin).parts


def copy_worktree_includes(
    origin_repo_root: Path,
    worktree_path: Path,
    *,
    max_rules_bytes: int = MAX_INCLUDE_RULES_BYTES,
    max_file_bytes: int = MAX_INCLUDE_FILE_BYTES,
    max_files: int = MAX_INCLUDE_FILES,
    max_total_bytes: int = MAX_INCLUDE_TOTAL_BYTES,
    max_scan_entries: int = MAX_INCLUDE_SCAN_ENTRIES,
    git_timeout: float = 60.0,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Copy git-ignored regular files matched by ``.worktreeinclude`` into ``worktree_path``."""
    include_path = origin_repo_root / WORKTREE_INCLUDE_FILENAME
    try:
        inc_st = os.lstat(include_path)
    except OSError:
        return (), ()
    if not stat.S_ISREG(inc_st.st_mode):
        return (), ()
    if inc_st.st_size > max_rules_bytes:
        return (), (f"{WORKTREE_INCLUDE_FILENAME} exceeds {max_rules_bytes} bytes",)
    try:
        text = include_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (), ()
    rules = _parse_gitignore(text)
    if not rules:
        return (), ()
    include_file = IgnoreFile(rules, (), 0)
    raw_lines = tuple(
        ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    )
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(origin_repo_root), "ls-files", "--others", "--ignored",
                "--exclude-standard", "--directory", "-z",
            ],
            capture_output=True,
            timeout=git_timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return (), ()
    if proc.returncode != 0 or not proc.stdout:
        return (), ()

    real_origin, real_wt = origin_repo_root.resolve(), worktree_path.resolve()
    candidates = []
    skipped: list[str] = []
    files = _ignored_files(real_origin, proc.stdout, include_file, raw_lines)
    for index, parts in enumerate(files):
        if index >= max_scan_entries:
            skipped.append(f"scan cap ({max_scan_entries})")
            break
        if _matches_include(include_file, parts):
            candidates.append(parts)

    copied: list[str] = []
    total_bytes = 0
    for parts in candidates:
        rel = "/".join(parts)
        if len(copied) >= max_files:
            skipped.append(f"file count limit ({max_files}) reached")
            break
        if _unsafe_path(real_origin, parts):
            skipped.append(f"{rel} (symlink)")
            continue
        src = real_origin.joinpath(*parts)
        try:
            st = src.lstat()
            if not stat.S_ISREG(st.st_mode):
                skipped.append(f"{rel} (not regular file)")
                continue
            if not src.resolve().is_relative_to(real_origin):
                skipped.append(f"{rel} (outside repo)")
                continue
        except OSError:
            continue
        if st.st_size > max_file_bytes:
            skipped.append(f"{rel} (exceeds {max_file_bytes} bytes)")
            continue
        if total_bytes + st.st_size > max_total_bytes:
            skipped.append(f"{rel} (total copy limit)")
            continue
        dst = real_wt.joinpath(*parts)
        if _unsafe_path(real_wt, parts) or dst.exists():
            skipped.append(f"{rel} (destination skipped)")
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        except (FileExistsError, NotADirectoryError, IsADirectoryError):
            skipped.append(f"{rel} (destination path conflict)")
            continue
        with contextlib.suppress(OSError):
            os.chmod(dst, stat.S_IMODE(st.st_mode))
        copied.append(rel)
        total_bytes += st.st_size
    return tuple(copied), tuple(skipped)


__all__ = [
    "MAX_INCLUDE_FILES",
    "MAX_INCLUDE_FILE_BYTES",
    "MAX_INCLUDE_RULES_BYTES",
    "MAX_INCLUDE_SCAN_ENTRIES",
    "MAX_INCLUDE_TOTAL_BYTES",
    "WORKTREE_INCLUDE_FILENAME",
    "copy_worktree_includes",
]
