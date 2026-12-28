"""Bounded observations of regular files during a turn, anchored to git where present."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .agent_ignore import IgnoreRules
from .agent_shell_readonly import is_readonly_shell
from .agent_tools import FileChange
from .agent_workspace_git import GitWorktree
from .platform_fs import is_symlink_or_junction, open_regular

MAX_ENTRIES = 20_000
MAX_DIRECTORIES = 1_024
MAX_HASH_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
EXIT_WAIT_SECONDS = 5.0
# Tools that can leave the workspace different than they found it.
MUTATING_TOOLS = frozenset({"Write", "Edit", "Bash", "Subagent"})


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

    def matches(self, info: os.stat_result) -> bool:
        """Whether ``info`` still describes the file this stamp was taken from."""
        return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, stat.S_IMODE(info.st_mode)) == (
            self.size, self.mtime, self.ctime, self.mode,
        )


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

    def stamp(self, path: str, info: os.stat_result, old: _Stamp | None) -> _Stamp:
        if old is not None and old.matches(info):
            return old
        size = info.st_size
        digest = None
        if size <= min(self.remaining, MAX_FILE_BYTES):
            self.remaining -= size
            try:
                fd = open_regular(path, os.O_RDONLY)
                with os.fdopen(fd, "rb") as handle:
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        digest = hashlib.sha256(handle.read(size)).digest()
            except OSError:
                pass  # Keep metadata for unreadable or concurrently replaced files.
        return _Stamp(
            size, info.st_mtime_ns, info.st_ctime_ns, stat.S_IMODE(info.st_mode), digest
        )


def _capture(root: Path, previous: Snapshot | None, exclude: str | None = None) -> Snapshot:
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
                if is_symlink_or_junction(directory):
                    continue
                rules = rules.enter(directory, root)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entries_left:
                        return result
                    entries_left -= 1
                    if os.path.normcase(entry.name) == ".git" or entry.path == exclude:
                        continue
                    child = (*parts, entry.name)
                    name = "/".join(child)
                    result.present.add(name)
                    try:
                        # Session output and storage require UTF-8 paths.
                        entry.name.encode("utf-8")
                        if entry.is_symlink() or (
                            os.name == "nt" and is_symlink_or_junction(Path(entry.path))
                        ):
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
                        result.files[name] = budget.stamp(entry.path, info, old)
                    except (OSError, UnicodeEncodeError):
                        continue
            result.listed.add("/".join(parts))
        except OSError:
            continue
    return result


def _visible(root: Path, name: str) -> bool:
    """Check a direct write beyond the scan budget without walking its siblings."""
    path = Path(name)
    if path.anchor or ".." in path.parts or ".git" in map(os.path.normcase, (root / path).parts):
        return False
    rules = IgnoreRules.for_directory(root, root)
    current = root
    try:
        for depth, part in enumerate(path.parts, 1):
            current /= part
            is_dir = depth < len(path.parts)
            if is_symlink_or_junction(current) or rules.ignored(path.parts[:depth], is_dir):
                return False
            if is_dir:
                rules = rules.enter(current, root)
        return current.is_file()
    except OSError:
        return False


def _diff(before: Snapshot, after: Snapshot) -> list[tuple[str, str]]:
    """Net changes between two observations, each with its change kind.

    A path missing from ``before`` counts as created only when its parent
    was fully enumerated; a truncated scan proves nothing either way.
    """
    changed: dict[str, str] = {}
    for path, stamp in after.files.items():
        old = before.files.get(path)
        if old is not None:
            if stamp.differs(old):
                changed[path] = "modified"
        elif before.missing(path):
            changed[path] = "created"
    # Paths first discovered together have no call order: use the last
    # write time with a deterministic tie-break.
    return sorted(changed.items(), key=lambda item: (after.files[item[0]].mtime, item[0]))


def _current(root: Path, name: str, seen: _Stamp | None) -> _Stamp | None:
    """Stamp a ledger path as it is now; ``None`` once it is no longer a regular file."""
    path = root / name
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if seen is not None and seen.matches(info):
        return seen
    return _HashBudget().stamp(str(path), info, None)


class WorkspaceObserver:
    """Session-wide attribution of workspace changes to the session's own processes.

    Changes are observed around the executions that can write: the lifetime
    of each foreground Bash call that is not read-only and, once a call
    moves to the background, the remaining lifetime of its process group.
    Write and Edit report their own path. A subagent session hands what it
    observes to its parent through ``sink``. Whatever other processes write
    between those executions is left unattributed.
    """

    def __init__(
        self,
        root: Path | None,
        background: Any = None,
        sink: Callable[[str, str, _Stamp | None], None] | None = None,
    ) -> None:
        self.root = root
        self.sink = sink
        self._lock = threading.Lock()
        # The session may store its live journal inside the workspace.
        # Ignore only that file across foreground and background Bash windows.
        self.excluded_path: str | None = None
        self._git = GitWorktree(root) if root is not None else None
        self._pending: dict[str, tuple[str, _Stamp | None]] = {}
        self._parked: dict[str, Snapshot] = {}  # Backgrounded commands awaiting exit
        self._foreground: Snapshot | None = None
        self._handoff: Callable[[str, Snapshot], None] | None = None
        self._observing: set[str] = set()
        subscribe = getattr(background, "subscribe", None)
        self._unsubscribe = (
            subscribe(self._on_event) if root is not None and callable(subscribe) else None
        )

    def _on_event(self, kind: str, payload: Any) -> None:
        if kind == "started":
            with self._lock:
                before, handoff = self._foreground, self._handoff
                self._foreground = self._handoff = None
            if before is not None and handoff is not None:
                handoff(str(getattr(payload, "command_id", "")), before)
        elif kind in ("completed", "terminated"):
            self._exit(getattr(payload, "command_id", None))

    def _exit(self, command_id: str | None) -> None:
        """Settle the background part of a command whose process group is gone."""
        if not command_id:
            return
        assert self.root is not None
        with self._lock:
            before = self._parked.get(command_id)
            if before is None or command_id in self._observing:
                return
            self._observing.add(command_id)
        try:
            after = _capture(self.root, before, self.excluded_path)
            with self._lock:
                # A turn may have reported changes while we were scanning.
                baseline = self._parked.pop(command_id)
                found = [(path, kind, after.files[path]) for path, kind in _diff(baseline, after)]
                for item in found:
                    self._pending.setdefault(item[0], (item[1], item[2]))
            if self.sink is not None:
                for item in found:
                    self.sink(*item)
        finally:
            with self._lock:
                self._parked.pop(command_id, None)
                self._observing.remove(command_id)

    def arm(self, before: Snapshot, handoff: Callable[[str, Snapshot], None]) -> None:
        """Announce the observation taken ahead of a foreground Bash call."""
        with self._lock:
            self._foreground, self._handoff = before, handoff

    def disarm(self, before: Snapshot) -> None:
        with self._lock:
            if self._foreground is before:
                self._foreground = self._handoff = None

    def park(self, command_id: str, snapshot: Snapshot) -> None:
        """Carry the handoff observation until the background command exits."""
        with self._lock:
            self._parked[command_id] = snapshot

    def reported(self, stamps: dict[str, _Stamp]) -> None:
        """Advance overlapping background windows only for files this turn reported."""
        if not stamps:
            return
        with self._lock:
            for command_id, before in self._parked.items():
                # The handoff snapshot also serves as a cache for ongoing scans.
                self._parked[command_id] = replace(before, files=before.files | stamps)
            # An exit can also land between take_pending() and reconciliation.
            for path, stamp in stamps.items():
                pending = self._pending.get(path)
                if pending is not None and pending[1] == stamp:
                    del self._pending[path]

    def flush(self, command_ids: Sequence[str]) -> None:
        """Settle commands whose processes a cancelled turn already terminated."""
        for command_id in command_ids:
            self._exit(command_id)

    def note(self, path: str, kind: str, stamp: _Stamp | None) -> None:
        """Receive one change observed by a subagent session."""
        with self._lock:
            self._pending.setdefault(path, (kind, stamp))

    def uncommitted(self, paths: Sequence[str]) -> set[str] | None:
        """Which of ``paths`` git still lists as changed; ``None`` where git cannot say."""
        return self._git.uncommitted(paths) if self._git is not None else None

    def take_pending(self) -> list[tuple[str, str, _Stamp | None]]:
        with self._lock:
            found = [(path, *item) for path, item in self._pending.items()]
            self._pending.clear()
        return found

    async def wait_idle(self) -> None:
        """Let exit observations already running land in the calling turn."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + EXIT_WAIT_SECONDS
        while self._observing and loop.time() < deadline:
            await asyncio.sleep(0.01)

    def close(self) -> None:
        """Unsubscribe from background command events; safe to call more than once."""
        unsub, self._unsubscribe = self._unsubscribe, None
        if callable(unsub):
            unsub()


class TurnChanges:
    """Attribute workspace changes to the tool executions of one turn.

    Each Bash call is observed right before it starts and right after its
    process group is gone, so only writes inside such an execution, or
    inside the lifetime of a command it moved to the background, reach the
    turn. A Bash command that can only read opens no observation at all:
    whatever changes meanwhile belongs to another process. ``refresh``
    reports the net difference against the turn's start and, inside a git
    repository, only the paths git still lists as uncommitted, so syncing
    or committing leaves the turn's list.
    """

    def __init__(self, observer: WorkspaceObserver, *, exclude: Path | None = None) -> None:
        observer.excluded_path = os.path.realpath(exclude) if exclude is not None else None
        self.root = observer.root
        self._observer = observer
        self._sink = observer.sink
        self.baseline: Snapshot | None = None
        self._latest: Snapshot | None = None
        self._lock = threading.Lock()
        self._entries: dict[str, str] = {}  # First observed kind per path
        self._prior: list[FileChange] = []  # Preserved across mid-turn workspace rebind
        self._seen: dict[str, _Stamp] = {}
        self._writes: set[str] = set()
        self._open: Snapshot | None = None

    def rebind(self, observer: WorkspaceObserver) -> None:
        """Switch future observations of an active turn onto ``observer``."""
        self.abandon()
        with self._lock:
            for path, kind in self._entries.items():
                if all(item.path != path for item in self._prior):
                    self._prior.append(FileChange(path, kind))
            observer.excluded_path = self._observer.excluded_path
            self.root = observer.root
            self._observer = observer
            self._sink = observer.sink
            self.baseline = None
            self._latest = None
            self._entries.clear()
            self._seen.clear()
            self._writes.clear()

    async def _capture(self) -> Snapshot:
        snapshot = await asyncio.to_thread(
            _capture, self.root, self._latest, self._observer.excluded_path
        )
        self._latest = snapshot
        return snapshot

    async def before_tool(self, name: str, arguments: dict[str, Any] | None = None) -> None:
        if self.root is None or name not in MUTATING_TOOLS:
            return
        command = (arguments or {}).get("command")
        if name == "Bash" and is_readonly_shell(command):
            return
        if self.baseline is None:
            self.baseline = await self._capture()
            if name == "Bash":
                self._arm(self.baseline)
            return
        if name == "Bash":
            # Earlier tools of this turn, or other processes, may have written since.
            self._arm(await self._capture())

    def _arm(self, before: Snapshot) -> None:
        self._open = before
        self._observer.arm(before, self._handed_off)

    async def after_tool(self, name: str, result: object) -> None:
        if self.root is None:
            return
        if name in ("Write", "Edit"):
            if isinstance(result, dict) and result.get("ok"):
                self.record_write(result.get("data", {}))
        elif name == "Bash":
            await self._close()

    def record_write(self, data: object) -> None:
        if not isinstance(data, dict):  # A clipped result is text.
            return
        path = data.get("path")
        if path and not data.get("unchanged"):
            with self._lock:
                self._writes.add(path)
                self._add(path, data["change"])

    async def refresh(self, *, final: bool) -> tuple[FileChange, ...]:
        """Return the net changes so far; ``final`` settles an interrupted call."""
        if self.root is None:
            return tuple(self._prior)
        if final:
            await self._close()
            await self._observer.wait_idle()
        for path, kind, stamp in self._observer.take_pending():
            with self._lock:
                # Only a direct Write/Edit result arrives without a stamp.
                if stamp is None:
                    self._writes.add(path)
                else:
                    self._seen[path] = stamp
                # Background exits already notified the parent at observation time.
                self._entries.setdefault(path, kind)
        if not self._entries:
            return tuple(self._prior)
        return await asyncio.to_thread(self._reconcile, final)

    def abandon(self) -> None:
        """Forget a call left open by an exit path that reports nothing."""
        before = self._take_open()
        if before is not None:
            self._observer.disarm(before)

    def _take_open(self) -> Snapshot | None:
        with self._lock:
            before, self._open = self._open, None
        return before

    async def _close(self) -> None:
        """Settle a call that returned without moving to the background."""
        before = self._take_open()
        if before is None:
            return
        self._observer.disarm(before)
        after = await self._capture()
        self._merge(before, after)

    def _handed_off(self, command_id: str, before: Snapshot) -> None:
        """Settle the foreground part; the rest is observed when the command exits."""
        if self._take_open() is not before:
            return
        assert self.root is not None
        after = _capture(self.root, before, self._observer.excluded_path)
        self._observer.park(command_id, after)
        self._merge(before, after)

    def _merge(self, before: Snapshot, after: Snapshot) -> None:
        with self._lock:
            self._latest = after
            for path, kind in _diff(before, after):
                self._seen[path] = after.files[path]
                self._add(path, kind, after.files[path])

    def _add(self, path: str, kind: str, stamp: _Stamp | None = None) -> None:
        """Record the first observed kind; called with the lock held."""
        if path in self._entries:
            return
        self._entries[path] = kind
        if self._sink is not None:
            self._sink(path, kind, stamp)

    def _reconcile(self, final: bool) -> tuple[FileChange, ...]:
        """Drop entries that are committed or no longer differ from the turn's start."""
        with self._lock:
            entries = list(self._entries)
        uncommitted = self._observer.uncommitted(entries)
        if uncommitted is not None:
            entries = [path for path in entries if path in uncommitted]
        kept = {path: stamp for path in entries if (stamp := self._changed_stamp(path))}
        if final:
            self._observer.reported(kept)
        with self._lock:
            self._entries = {
                path: kind for path, kind in self._entries.items() if path in kept
            }
            seen_paths = {item.path for item in self._prior}
            return (
                *self._prior,
                *(
                    FileChange(path, kind)
                    for path, kind in self._entries.items()
                    if path not in seen_paths
                ),
            )

    def _changed_stamp(self, path: str) -> _Stamp | None:
        baseline = self.baseline
        seen = self._seen.get(path)
        if seen is None and not (path in self._writes and _visible(self.root, path)):
            # Known only from a direct write that the scan cannot see.
            return None
        current = _current(self.root, path, seen)
        if current is None:
            return None
        old = baseline.files.get(path) if baseline is not None else None
        return current if old is None or current.differs(old) else None
