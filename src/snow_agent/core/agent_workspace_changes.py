"""Bounded, Git-independent observations of regular files during a turn."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .agent_ignore import IgnoreRules
from .agent_tools import FileChange

MAX_ENTRIES = 20_000
MAX_DIRECTORIES = 1_024
MAX_HASH_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_CHECKPOINTS = 4


@dataclass(frozen=True)
class _Stamp:
    size: int
    mtime: int
    ctime: int
    mode: int
    digest: bytes | None

    def differs(self, other: _Stamp) -> bool:
        if self.size != other.size or self.mode != other.mode:
            return True
        if self.digest is not None and other.digest is not None:
            return self.digest != other.digest
        return self.mtime != other.mtime


@dataclass
class Snapshot:
    files: dict[str, _Stamp] = field(default_factory=dict)
    # Only infer creation when the old parent was fully enumerated. A new
    # subtree inherits that proof from its first missing component.
    listed: set[str] = field(default_factory=set)
    present: set[str] = field(default_factory=set)

    def missing(self, name: str) -> bool:
        while name not in self.present:
            name = name.rpartition("/")[0]
            if name in self.listed:
                return True
            if not name:
                break
        return False


@dataclass
class _HashBudget:
    remaining: int = MAX_HASH_BYTES

    def stamp(self, entry: os.DirEntry, info: os.stat_result, old: _Stamp | None) -> _Stamp:
        size, mtime, ctime = info.st_size, info.st_mtime_ns, info.st_ctime_ns
        mode = stat.S_IMODE(info.st_mode)
        if old and (size, mtime, ctime, mode) == (old.size, old.mtime, old.ctime, old.mode):
            return old
        digest = None
        if size <= min(self.remaining, MAX_FILE_BYTES):
            self.remaining -= size
            try:
                fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        digest = hashlib.sha256(handle.read(size)).digest()
            except OSError:
                pass  # Keep metadata for unreadable or concurrently replaced files.
        return _Stamp(size, mtime, ctime, mode, digest)


def _capture(root: Path, previous: Snapshot | None) -> Snapshot:
    result = Snapshot()
    if ".git" in root.parts:
        return result
    budget = _HashBudget()
    entries_left = MAX_ENTRIES
    queue = deque([(root, (), IgnoreRules.for_directory(root, root))])
    for _ in range(MAX_DIRECTORIES):
        if not queue or not entries_left:
            break
        directory, parts, rules = queue.popleft()
        try:
            if directory != root:
                if directory.is_symlink():
                    continue
                rules = rules.enter(directory, root)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entries_left:
                        return result
                    entries_left -= 1
                    if entry.name == ".git":
                        continue
                    child = (*parts, entry.name)
                    name = "/".join(child)
                    result.present.add(name)
                    try:
                        # Session output and storage require UTF-8 paths.
                        entry.name.encode("utf-8")
                        if entry.is_symlink():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                        if rules.ignored(child, is_dir):
                            continue
                        if is_dir:
                            queue.append((Path(entry.path), child, rules))
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        old = previous.files.get(name) if previous else None
                        result.files[name] = budget.stamp(entry, info, old)
                    except (OSError, UnicodeEncodeError):
                        continue
            result.listed.add("/".join(parts))
        except OSError:
            continue
    return result


def _visible(root: Path, name: str) -> bool:
    """Check a direct write beyond the scan budget without walking its siblings."""
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or ".git" in (root / path).parts:
        return False
    rules = IgnoreRules.for_directory(root, root)
    current = root
    try:
        for depth, part in enumerate(path.parts, 1):
            current /= part
            is_dir = depth < len(path.parts)
            if current.is_symlink() or rules.ignored(path.parts[:depth], is_dir):
                return False
            if is_dir:
                rules = rules.enter(current, root)
        return current.is_file()
    except OSError:
        return False


class TurnChanges:
    """Observe the first possible mutation, tool order and net changes at exit."""

    def __init__(self, root: Path | None, baseline: Snapshot | None = None) -> None:
        self.root = root
        self.baseline = baseline
        self.current = baseline
        self._order: dict[str, None] = {}
        self._last: tuple[FileChange, ...] = ()
        self._writes: dict[str, str] = {}
        self._pending = baseline is not None
        self._checkpoints = 0

    async def before_tool(self, name: str) -> None:
        if self.root is None or name not in ("Write", "Edit", "Bash", "Subagent"):
            return
        if self.baseline is None:
            self.baseline = await asyncio.to_thread(_capture, self.root, None)
        elif self._pending:
            # Observe subprocess writes before the next mutating tool, even
            # when both calls belong to one batch.
            await self.refresh(final=False)
        self._pending = name in ("Bash", "Subagent")

    def record_write(self, data: object) -> None:
        if not isinstance(data, dict):  # A clipped result is text.
            return
        path = data.get("path")
        if path and not data.get("unchanged"):
            self._writes.setdefault(path, data["change"])
            self._order[path] = None

    async def refresh(self, *, final: bool) -> tuple[FileChange, ...]:
        if self.root is None or self.baseline is None:
            return ()
        if final or self._checkpoints < MAX_CHECKPOINTS:
            self._checkpoints += 1
            return await asyncio.to_thread(self._compare)
        return self._last

    def _compare(self) -> tuple[FileChange, ...]:
        assert self.root is not None and self.baseline is not None
        before = self.baseline
        after = self.current = _capture(self.root, before)
        changed: dict[str, str] = {}
        for path, stamp in after.files.items():
            old = before.files.get(path)
            if old is not None:
                if stamp.differs(old):
                    changed[path] = "modified"
            elif before.missing(path):
                changed[path] = "created"
            elif path in self._writes:
                changed[path] = self._writes[path]
        for path, kind in self._writes.items():
            if path not in after.files and _visible(self.root, path):
                changed[path] = kind
        # Calls have an observed order. For several paths first discovered
        # together, use the last write time with a deterministic tie-break.
        unseen = changed.keys() - self._order.keys()
        for path in sorted(unseen, key=lambda p: (after.files[p].mtime, p)):
            self._order[path] = None
        self._last = tuple(FileChange(p, changed[p]) for p in self._order if p in changed)
        return self._last
