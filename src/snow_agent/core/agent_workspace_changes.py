"""Attribute files to tool writes. A shared directory cannot identify its writers."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import threading
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .agent_ignore import IgnoreRules
from .agent_shell_writes import ShellWrites, write_observer
from .agent_tools import FileChange
from .agent_workspace_git import GitWorktree
from .logutil import log_event
from .platform_fs import is_symlink_or_junction, open_regular

# Budget targets emitted by one command, never unrelated directory entries.
MAX_ENTRIES = 4096
MAX_FILE_BYTES = 1024 * 1024
MAX_HASH_BYTES = 32 * MAX_FILE_BYTES


def _visible(root: Path, name: str) -> bool:
    """Check only the named target, never its siblings."""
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


def _relative(root: Path, path: str) -> str | None:
    try:
        path.encode("utf-8")
        if not path or "\0" in path:
            return None
        return Path(os.path.abspath(root / path)).relative_to(root).as_posix()
    except (OSError, ValueError):
        return None


def _digest(target: Path) -> bytes | None:
    """A negative filter for rewrites of identical content, never a source of paths."""
    try:
        info = target.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE_BYTES:
            with os.fdopen(open_regular(str(target), os.O_RDONLY), "rb") as stream:
                return hashlib.sha256(stream.read(MAX_FILE_BYTES)).digest()
    except OSError:
        pass
    return None


class WorkspaceObserver:
    """The session owns outstanding receipts until each process group exits."""

    def __init__(
        self,
        root: Path | None,
        background: Any = None,
        sink: Callable[[dict[str, str], bool], None] | None = None,
    ) -> None:
        self.root = root
        self.sink = sink
        self._lock = threading.RLock()
        self._git = GitWorktree(root) if root is not None else None
        self._pending: dict[str, str] = {}
        self._incomplete = False
        self._parked: dict[str, ShellWrites] = {}
        self._foreground: dict[int, ShellWrites] = {}
        subscribe = getattr(background, "subscribe", None)
        self._unsubscribe = (
            subscribe(self._on_event) if root is not None and callable(subscribe) else None
        )

    def _on_event(self, kind: str, payload: Any) -> None:
        command_id = getattr(payload, "command_id", None)
        if not command_id:
            return
        with self._lock:
            if kind == "started":
                trace = self._foreground.pop(threading.get_ident(), None)
                if trace is not None:
                    self._parked[command_id] = trace
                    self._receive(trace, final=False)
            elif kind in ("completed", "terminated"):
                self._exit(command_id)

    def _exit(self, command_id: str) -> None:
        trace = self._parked.pop(command_id, None)
        if trace is not None:
            self._receive(trace, final=True)

    def _receive(self, trace: ShellWrites, *, final: bool) -> None:
        assert self.root is not None
        try:
            found: dict[str, str] = {}
            for target, kind in trace.drain():
                name = _relative(self.root, target)
                if name and name not in found:
                    if len(found) >= MAX_ENTRIES:
                        trace.incomplete = True
                        break
                    found[name] = kind
            self.note(found, trace.incomplete)
        finally:
            if final:
                trace.close()

    def _register(self, trace: ShellWrites) -> None:
        with self._lock:
            self._foreground[threading.get_ident()] = trace

    @contextmanager
    def observe(self):
        """Run in the synchronous worker, including cancellation and clipped results."""
        tid = threading.get_ident()
        token = write_observer.set(self._register if self.root else None)
        try:
            yield
        finally:
            write_observer.reset(token)
            with self._lock:
                trace = self._foreground.pop(tid, None)
                if trace is not None:
                    self._receive(trace, final=True)

    def flush(self, command_ids: Sequence[str]) -> None:
        with self._lock:
            for command_id in command_ids:
                self._exit(command_id)

    def note(self, writes: dict[str, str], incomplete: bool) -> None:
        """Shared-workspace children forward only their own receipts."""
        with self._lock:
            self._incomplete |= incomplete
            for path, kind in writes.items():
                self._pending.setdefault(path, kind)
            if self.sink is not None:
                self.sink(writes, incomplete)

    def take_pending(self) -> tuple[dict[str, str], bool]:
        with self._lock:
            found, self._pending = self._pending, {}
            incomplete, self._incomplete = self._incomplete, False
        return found, incomplete

    def uncommitted(self, paths: Sequence[str]) -> set[str] | None:
        return self._git.uncommitted(paths) if self._git is not None else None

    def close(self) -> None:
        unsub, self._unsubscribe = self._unsubscribe, None
        if callable(unsub):
            unsub()
        with self._lock:
            for trace in self._parked.values():
                trace.close()
            self._parked.clear()
            for trace in self._foreground.values():
                trace.close()
            self._foreground.clear()


class TurnChanges:
    """First write kind per path, with Git only subtracting clean paths."""

    def __init__(self, observer: WorkspaceObserver, *, exclude: Path | None = None) -> None:
        self.root = observer.root
        self._observer = observer
        self._excluded = os.path.realpath(exclude) if exclude is not None else None
        self._lock = threading.Lock()
        self._entries: dict[str, str] = {}
        self._prior: list[FileChange] = []
        self._original: dict[str, bytes | None] = {}
        self.incomplete = False

    def rebind(self, observer: WorkspaceObserver) -> None:
        with self._lock:
            for path, kind in self._entries.items():
                if all(item.path != path for item in self._prior):
                    self._prior.append(FileChange(path, kind))
            self.root = observer.root
            self._observer = observer
            self._entries.clear()
            self._original.clear()

    async def before_tool(self, name: str, arguments: dict[str, Any]) -> None:
        if self.root is None:
            return
        # Remember only a digest for a known overwrite. It can suppress a
        # no-op, but can never establish that a write happened.
        if name in ("Write", "Edit"):
            path = arguments.get("file_path")
        elif name == "Bash":
            path = ShellWrites.single_output(arguments)
        else:
            return
        if not isinstance(path, str):
            return
        rel = _relative(self.root, path)
        with self._lock:
            need = (
                bool(rel)
                and rel not in self._entries
                and rel not in self._original
                and len(self._original) < MAX_HASH_BYTES // MAX_FILE_BYTES
            )
        if need and rel is not None:
            digest = await asyncio.to_thread(self._original_digest, rel)
            with self._lock:
                self._original.setdefault(rel, digest)

    def _original_digest(self, path: str) -> bytes | None:
        assert self.root is not None
        return _digest(self.root / path) if _visible(self.root, path) else None

    def record_write(self, data: object) -> None:
        if not isinstance(data, dict) or self.root is None:
            return
        path = data.get("path")
        if not isinstance(path, str) or data.get("unchanged"):
            return
        rel = _relative(self.root, path)
        if rel:
            with self._lock:
                self._entries.setdefault(rel, data["change"])
            if self._observer.sink is not None:
                self._observer.sink({rel: data["change"]}, False)

    def collect(self) -> None:
        pending, incomplete = self._observer.take_pending()
        with self._lock:
            if incomplete and not self.incomplete:
                self.incomplete = True
                log_event("agent_files_incomplete", reason="shell_write_coverage")
            for path, kind in pending.items():
                self._entries.setdefault(path, kind)

    async def refresh(self, *, final: bool) -> tuple[FileChange, ...]:
        self.collect()
        with self._lock:
            if self.root is None or not self._entries:
                return tuple(self._prior)
        return await asyncio.to_thread(self._reconcile)

    def _reconcile(self) -> tuple[FileChange, ...]:
        assert self.root is not None
        with self._lock:
            entries = dict(self._entries)
            original = dict(self._original)
            prior = list(self._prior)
        kept = [
            path for path in entries
            if str(self.root / path) != self._excluded and _visible(self.root, path)
            and (not original.get(path) or _digest(self.root / path) != original[path])
        ]
        uncommitted = self._observer.uncommitted(kept) if kept else None
        seen = {item.path for item in prior}
        return (
            *prior,
            *(
                FileChange(path, entries[path]) for path in kept
                if path not in seen and (uncommitted is None or path in uncommitted)
            ),
        )
