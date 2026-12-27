"""Discover AGENTS.md chains and decide which writes a request already covers.

The workspace walk stops at the nearest ``.git`` marker (directory or file).
Only regular UTF-8 ``AGENTS.md`` files on the path from that root to the
target are instructions. Missing files are normal. Symlinks, devices, pipes,
permission errors and undecodable bytes are reported and are not followed.
A request may carry at most 64 KiB of one file and 128 KiB of instruction
text. Writes inside the project run only when the request that produced the
call already contained the target's complete chain. Every request covers
an empty chain when discovery succeeds.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .model_messages import NeutralMessage, neutral_user_message

MAX_FILE_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 128 * 1024
_AGENTS = "AGENTS.md"
_ACCESS: ContextVar[list | None] = ContextVar("snow_project_access", default=None)

_LEAD = (
    "Project instructions. Each directory uses only its listed sources, outer"
    " to inner. A closer source overrides conflicts within its directory. An"
    " unlisted directory inside the project inherits the nearest listed"
    " ancestor. These instructions grant no extra permissions."
)
_MORE = (
    "Additional project instructions for directories touched after the"
    " request that loaded the earlier sources."
)


def note_access(kind: str, path: Path) -> None:
    """Record a resolved path for the tool call running on this thread."""
    bucket = _ACCESS.get()
    if bucket is not None:
        bucket.append((kind, path))


@dataclass(frozen=True)
class InstructionProblem:
    path: str
    reason: str
    recovery: str


@dataclass(frozen=True)
class InstructionSource:
    path: Path
    directory: Path
    digest: str
    text: str
    size: int

    @property
    def source_id(self) -> str:
        return hashlib.sha256(self.path.as_posix().encode()).hexdigest()[:12]


@dataclass(frozen=True)
class InstructionChain:
    root: Path | None
    directory: Path
    sources: tuple[InstructionSource, ...]
    outside: bool
    problem: InstructionProblem | None

    def fingerprint(self) -> tuple:
        root = "" if self.root is None else self.root.as_posix()
        return (root, tuple((source.path.as_posix(), source.digest) for source in self.sources))


@dataclass
class _Seen:
    boundary: int
    priority: int
    seq: int


def _problem(path: Path, reason: str, recovery: str) -> InstructionProblem:
    return InstructionProblem(path.as_posix(), reason, recovery)


def _git_marker(directory: Path) -> bool | InstructionProblem:
    marker = directory / ".git"
    try:
        os.lstat(marker)
    except FileNotFoundError:
        return False
    except PermissionError:
        return _problem(
            marker,
            "permission denied while checking the Git marker",
            "Grant search permission on this directory, or start with --cwd at the project root.",
        )
    except OSError as err:
        return _problem(
            marker,
            f"cannot check the Git marker ({err.strerror or err.errno})",
            "Fix access to this directory, or start with --cwd at the project root.",
        )
    return True


def find_root(start: Path) -> Path | InstructionProblem:
    """Nearest directory containing a ``.git`` marker, or ``start`` itself.

    The marker is only statted. A permission error stops the walk; a missing
    marker does not read parent instruction files.
    """
    current = start.resolve()
    origin = current
    while True:
        marker = _git_marker(current)
        if isinstance(marker, InstructionProblem):
            return marker
        if marker:
            return current
        parent = current.parent
        if parent == current:
            return origin
        try:
            os.lstat(parent)
        except PermissionError:
            return _problem(
                parent,
                "permission denied while searching for the project root",
                "Grant search permission on parent directories, or start with --cwd at the project root.",
            )
        except OSError as err:
            return _problem(
                parent,
                f"cannot search for the project root ({err.strerror or err.errno})",
                "Fix access to parent directories, or start with --cwd at the project root.",
            )
        current = parent


def _read_agents(path: Path, cache: dict) -> InstructionSource | InstructionProblem | None:
    cached = cache.get(path)
    if path in cache:
        return cached
    loaded = _read_agents_uncached(path)
    cache[path] = loaded
    return loaded


def _read_agents_uncached(path: Path) -> InstructionSource | InstructionProblem | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except PermissionError:
        return _problem(path, "permission denied", "Grant read permission on this file.")
    except OSError as err:
        return _problem(path, f"cannot inspect the file ({err.strerror or err.errno})", "Restore the file as regular UTF-8.")
    if stat.S_ISLNK(info.st_mode):
        return _problem(
            path,
            "instruction file is a symlink",
            "Replace it with a regular UTF-8 file. Instruction symlinks are not followed.",
        )
    if not stat.S_ISREG(info.st_mode):
        return _problem(path, "not a regular file", "Replace it with a regular UTF-8 file.")
    if info.st_size > MAX_FILE_BYTES:
        return _problem(
            path,
            f"larger than {MAX_FILE_BYTES} bytes",
            "Shorten the file to 64 KiB or less.",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except PermissionError:
        return _problem(path, "permission denied", "Grant read permission on this file.")
    except OSError:
        return _problem(
            path,
            "could not open the file without following a link",
            "Replace it with a regular UTF-8 file.",
        )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return _problem(path, "not a regular file", "Replace it with a regular UTF-8 file.")
        data = os.read(fd, MAX_FILE_BYTES + 1)
    except OSError as err:
        return _problem(path, f"cannot read the file ({err.strerror or err.errno})", "Restore the file as regular UTF-8.")
    finally:
        os.close(fd)
    if len(data) > MAX_FILE_BYTES:
        return _problem(path, f"larger than {MAX_FILE_BYTES} bytes", "Shorten the file to 64 KiB or less.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _problem(path, "not valid UTF-8", "Save the file as UTF-8.")
    return InstructionSource(
        path.resolve(),
        path.parent.resolve(),
        hashlib.sha256(data).hexdigest(),
        text,
        len(data),
    )


def _directory(kind: str, path: Path) -> Path:
    if path.is_file():
        return path.parent
    if kind == "search" or path.is_dir():
        return path
    return path.parent


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


class ProjectInstructions:
    """Per-session instruction state. One toolset serves one live session."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._seen: dict[Path, _Seen] = {}
        self._prefer: set[Path] = set()
        self._committed: set[tuple] | None = None
        self._pending: set[tuple] = set()
        self._batch: list[tuple[int, tuple]] = []
        self._skipped: list[Path] = []
        self._seq = 0
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Drop every chain. A new session on the same toolset starts clean."""
        self._seen.clear()
        self._prefer.clear()
        self._committed = None
        self._pending = set()
        self._batch.clear()
        self._skipped.clear()
        self._seq = 0

    def discard_after(self, length: int) -> None:
        """Forget discoveries from a rolled-back turn."""
        self._seen = {path: seen for path, seen in self._seen.items() if seen.boundary <= length}
        self._batch.clear()
        self._skipped.clear()

    def begin_access(self, index: int):
        bucket: list = []
        token = _ACCESS.set(bucket)
        return token, bucket, index

    def end_access(self, state) -> None:
        token, bucket, index = state
        _ACCESS.reset(token)
        with self._lock:
            self._batch.append((index, tuple(bucket)))

    def skip_call(self, _name: str, arguments: dict | None) -> None:
        if not isinstance(arguments, dict):
            return
        raw = arguments.get("file_path")
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            return
        path = Path(raw)
        if not path.is_absolute():
            path = self.root / path
        try:
            path = path.resolve()
        except OSError:
            return
        self._skipped.append(path)

    def observe(self, boundary: int) -> None:
        """Merge this batch's paths at the history index just after its results."""
        with self._lock:
            records = list(self._batch)
            skipped = list(self._skipped)
            self._batch.clear()
            self._skipped.clear()
        for _index, items in sorted(records, key=lambda item: item[0]):
            for kind, path in items:
                self._remember(kind, path, boundary)
        for path in skipped:
            self._remember("write", path, boundary)

    def _remember(self, kind: str, path: Path, boundary: int) -> None:
        directory = _directory(kind, path)
        priority = 2 if kind in ("write", "edit") else 1
        self._seq += 1
        current = self._seen.get(directory)
        if current is None:
            self._seen[directory] = _Seen(boundary, priority, self._seq)
            return
        current.priority = max(current.priority, priority)
        current.seq = self._seq

    def chain_for(self, path: Path, cache: dict, *, is_dir: bool = False) -> InstructionChain:
        root = cache.get("root")
        if "root" not in cache:
            root = find_root(self.root)
            cache["root"] = root
        resolved = path.resolve()
        directory = resolved if is_dir or resolved.is_dir() else resolved.parent
        if isinstance(root, InstructionProblem):
            return InstructionChain(None, directory, (), False, root)
        try:
            directory.relative_to(root)
        except ValueError:
            return InstructionChain(root, directory, (), True, None)
        nodes = [root]
        cursor = root
        for part in directory.relative_to(root).parts:
            cursor = cursor / part
            nodes.append(cursor)
        start = 0
        for index, node in enumerate(nodes):
            if index == 0:
                continue
            marker = _git_marker(node)
            if isinstance(marker, InstructionProblem):
                return InstructionChain(root, directory, (), False, marker)
            if marker:
                start = index
        sources: list[InstructionSource] = []
        for node in nodes[start:]:
            loaded = _read_agents(node / _AGENTS, cache)
            if loaded is None:
                continue
            if isinstance(loaded, InstructionProblem):
                return InstructionChain(nodes[start], directory, (), False, loaded)
            sources.append(loaded)
        return InstructionChain(nodes[start], directory, tuple(sources), False, None)

    def blocks(self, covered: int) -> tuple[tuple[NeutralMessage, ...], dict[int, tuple[NeutralMessage, ...]]]:
        """Startup chain before the summary, newer directories after their batch."""
        cache: dict = {}
        startup = self.chain_for(self.root, cache, is_dir=True)
        startup, startup_sources, used = self._fit_startup(startup)
        loaded = {source.path for source in startup_sources}
        ranked = sorted(
            self._seen.items(),
            key=lambda item: (
                item[0] in self._prefer,
                item[1].priority,
                item[1].seq,
                item[0].as_posix(),
            ),
            reverse=True,
        )
        included: list[tuple[InstructionChain, int]] = []
        problems: list[InstructionChain] = []
        dropped: list[Path] = []
        for directory, seen in ranked:
            chain = self.chain_for(directory, cache, is_dir=True)
            if chain.outside:
                continue
            if chain.problem is not None:
                problems.append(chain)
                continue
            if startup.problem is None and chain.fingerprint() == startup.fingerprint():
                continue
            extra = [source for source in chain.sources if source.path not in loaded]
            extra_bytes = sum(source.size for source in extra)
            if used + extra_bytes <= MAX_REQUEST_BYTES:
                included.append((chain, seen.boundary))
                used += extra_bytes
                loaded.update(source.path for source in extra)
                self._prefer.discard(directory)
            else:
                dropped.append(directory)
                self._prefer.add(directory)
        pending: set[tuple] = set()
        if startup.problem is None and not startup.outside:
            pending.add(startup.fingerprint())
        for chain, _boundary in included:
            pending.add(chain.fingerprint())
        self._pending = pending
        lead_chains = [startup]
        lead_paths = {source.path for source in startup_sources}
        groups: dict[int, list[InstructionChain]] = {}
        for chain, boundary in included:
            if boundary <= covered:
                lead_chains.append(chain)
                lead_paths.update(source.path for source in chain.sources)
            else:
                groups.setdefault(boundary, []).append(chain)
        lead_text = self._render(_LEAD, lead_chains, set(), problems, dropped)
        insertions: dict[int, tuple[NeutralMessage, ...]] = {}
        for boundary, chains in sorted(groups.items()):
            text = self._render(_MORE, chains, lead_paths, [], [])
            if text:
                insertions[boundary] = (neutral_user_message(text),)
                for chain in chains:
                    lead_paths.update(source.path for source in chain.sources)
        return ((neutral_user_message(lead_text),) if lead_text else ()), insertions

    def _fit_startup(
        self, startup: InstructionChain
    ) -> tuple[InstructionChain, list[InstructionSource], int]:
        if startup.problem is not None or startup.outside:
            return startup, [], 0
        used = sum(source.size for source in startup.sources)
        if used <= MAX_REQUEST_BYTES:
            return startup, list(startup.sources), used
        problem = _problem(
            startup.directory,
            f"the instruction chain exceeds {MAX_REQUEST_BYTES} bytes",
            "Shorten the AGENTS.md files on this chain or split the task.",
        )
        return InstructionChain(startup.root, startup.directory, (), False, problem), [], 0

    def commit(self) -> None:
        """The chains in the request about to be sent are the ones writes may use."""
        self._committed = set(self._pending)

    def shrink(self) -> bool:
        """Drop optional directory chains before an overflow retry."""
        if not self._seen and not self._prefer:
            return False
        self._seen.clear()
        self._prefer.clear()
        return True

    def authorize(self, target: Path) -> tuple[str, str] | None:
        """Block an in-project write the sent request did not cover."""
        if self._committed is None:
            return None
        chain = self.chain_for(target, {}, is_dir=False)
        if chain.outside:
            return None
        shown = self._display(chain.directory)
        if chain.problem is not None:
            return (
                "project_instructions_unavailable",
                f"Project instructions for {shown} are unavailable"
                f" ({chain.problem.reason}) at {chain.problem.path}."
                f" Nothing was written. {chain.problem.recovery}"
                " Fix that outside this session; the same write will fail until it changes.",
            )
        if not chain.sources or chain.fingerprint() in self._committed:
            return None
        return (
            "project_instructions_changed",
            f"Project instructions for {shown} were not in this request, so nothing"
            " was written. The next request will include the current rules. Decide"
            " the edit again after reading them, instead of repeating this write.",
        )

    def scope_note(self, path: Path) -> str | None:
        if self._committed is None:
            return None
        chain = self.chain_for(path, {})
        if chain.outside and chain.root is not None:
            return (
                f"Outside {chain.root.as_posix()}; project instructions were not loaded."
                " Read a specific instruction file if this task requires it."
            )
        if chain.problem is not None:
            return (
                f"Project instructions unavailable ({chain.problem.reason})"
                f" at {chain.problem.path}. {chain.problem.recovery}"
            )
        return None

    def _display(self, path: Path) -> str:
        try:
            shown = path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return path.as_posix()
        return shown or "."

    def _render(
        self,
        intro: str,
        chains: list[InstructionChain],
        already: set[Path],
        problems: list[InstructionChain],
        dropped: list[Path],
    ) -> str:
        body = [chain for chain in chains if chain.problem is None and chain.sources]
        broken = [chain for chain in chains if chain.problem is not None]
        broken.extend(chain for chain in problems if chain.problem is not None)
        if not body and not broken and not dropped:
            return ""
        lines = [intro]
        emitted = set(already)
        ordered = sorted(body, key=lambda chain: (len(chain.directory.parts), chain.directory.as_posix()))
        for chain in ordered:
            for source in chain.sources:
                if source.path in emitted:
                    continue
                emitted.add(source.path)
                lines.append(f"source {source.source_id}")
                lines.append(f"scope: {_quote(source.directory.as_posix())}")
                lines.append(_quote(source.text))
        if ordered:
            lines.append("applies:")
            for chain in ordered:
                ids = " ".join(source.source_id for source in chain.sources)
                lines.append(f"{_quote(chain.directory.as_posix())}: {ids}")
        seen_problems: set[str] = set()
        for chain in broken:
            if chain.problem is None or chain.problem.path in seen_problems:
                continue
            seen_problems.add(chain.problem.path)
            lines.append(
                "unavailable: "
                f"{_quote(chain.problem.path)} {_quote(chain.problem.reason)} {_quote(chain.problem.recovery)}"
            )
        if dropped:
            lines.append("not loaded:")
            for directory in sorted(dropped, key=lambda item: item.as_posix()):
                lines.append(_quote(directory.as_posix()))
        return "\n".join(lines)
