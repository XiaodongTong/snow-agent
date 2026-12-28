"""Local Git working trees for the chat project picker."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml
from .platform_fs import is_symlink_or_junction


def _skip_directory(name: str, *, top_level: bool) -> bool:
    return (
        name.startswith(".")
        or (top_level and os.name == "nt" and name.casefold() in {
            "appdata", "application data", "local settings", "cookies", "recent",
            "sendto", "start menu", "templates", "nethood", "printhood", "my documents",
            "onedrive",
        })
        or name in {"node_modules", "__pycache__"}
        or (top_level and name in {"Library", "Applications"})
    )


def _discoverable(path: Path, home: Path) -> bool:
    """Apply the walk's directory rules to cached and explicitly opened paths."""
    in_home = path.is_relative_to(home)
    parts = path.relative_to(home).parts if in_home else path.parts
    return not any(
        _skip_directory(part, top_level=in_home and index == 0)
        for index, part in enumerate(parts)
    )


def git_head_path(root: Path) -> Path | None:
    """Resolve the HEAD of a checkout, including worktrees and submodules."""
    marker = root / ".git"
    try:
        if marker.is_dir():
            return marker / "HEAD"
        if marker.is_file():
            with marker.open("rb") as stream:
                line = stream.readline(4096)
            if line.startswith(b"gitdir: ") and b"\0" not in line:
                return root / os.fsdecode(line[8:].rstrip()) / "HEAD"
    except (OSError, ValueError):
        pass
    return None


def is_project(root: Path) -> bool:
    head = git_head_path(root)
    return head is not None and head.is_file()


@dataclass(frozen=True)
class RepoStatus:
    """Branch name plus uncommitted changes and commits versus the recorded upstream."""

    branch: str
    dirty: int
    ahead: int
    behind: int


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        return 0
    return value if value > 0 else 0


def parse_repo_status(output: str) -> RepoStatus:
    """Read ``git status --porcelain=v2 --branch`` without requiring a clean parse of every line."""
    branch = ""
    ahead = behind = dirty = 0
    for line in output.splitlines():
        if line.startswith("# branch.head "):
            value = line.removeprefix("# branch.head ").strip()
            branch = "HEAD" if value == "(detached)" else value
        elif line.startswith("# branch.ab "):
            for part in line.removeprefix("# branch.ab ").split():
                if part.startswith("+"):
                    ahead = _count(part[1:])
                elif part.startswith("-"):
                    behind = _count(part[1:])
        elif line[:1] in {"1", "2", "u", "?"}:
            dirty += 1
    return RepoStatus(branch, dirty, ahead, behind)


def read_repo_status(root: Path) -> RepoStatus | None:
    """One checkout's status, or None when Git cannot answer."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            [
                "git", "--no-optional-locks", "-C", str(root),
                "status", "--porcelain=v2", "--branch",
            ],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    status = parse_repo_status(result.stdout)
    return status if status.branch else None


def read_repo_statuses(paths: Sequence[Path], cancelled: Event) -> dict[Path, RepoStatus]:
    """Read many checkouts at once. A cancelled scan keeps the answers already in hand."""
    if cancelled.is_set() or not paths:
        return {}
    found: dict[Path, RepoStatus] = {}
    pool = ThreadPoolExecutor(max_workers=min(8, len(paths)))
    try:
        futures = {pool.submit(read_repo_status, path): path for path in paths}
        for future in as_completed(futures):
            if cancelled.is_set():
                break
            try:
                status = future.result()
            except (OSError, subprocess.SubprocessError):
                status = None
            if status is not None:
                found[futures[future]] = status
    finally:
        pool.shutdown(wait=not cancelled.is_set(), cancel_futures=True)
    return found


def current_project(workspace: Path) -> Path | None:
    return next((p for p in (workspace, *workspace.parents) if is_project(p)), None)


def scan_projects(root: Path, cancelled: Event) -> set[Path]:
    """Walk directories once, including nested checkouts but never following links."""
    found: set[Path] = set()
    start = str(root)
    pending = [start]
    while pending and not cancelled.is_set():
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if cancelled.is_set():
                        break
                    if entry.name == ".git":
                        path = Path(directory)
                        if is_project(path):
                            found.add(path)
                    elif not _skip_directory(entry.name, top_level=directory == start):
                        try:
                            if entry.is_dir(follow_symlinks=False) and not (
                                os.name == "nt" and is_symlink_or_junction(Path(entry.path))
                            ):
                                pending.append(entry.path)
                        except OSError:
                            continue
        except OSError:
            if directory == start:
                raise
    return found


def _cached_paths(cache: Path) -> set[Path]:
    try:
        values = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return set()
    if not isinstance(values, list):
        return set()
    return {
        Path(value) for value in values
        if isinstance(value, str) and "\0" not in value and Path(value).is_absolute()
    }


def load_projects(
    workspace: Path, *, refresh: bool, cancelled: Event
) -> tuple[list[Path], bool]:
    """Reuse live entries, rescanning on demand or when the cache is empty."""
    cache = resolve_config_dir() / "projects.json"
    home = Path.home().resolve()
    cached = _cached_paths(cache)
    projects = {
        p for p in cached
        if not cancelled.is_set() and _discoverable(p, home) and is_project(p)
    }
    active = current_project(workspace)
    if refresh or not projects:
        projects = {p for p in projects if not p.is_relative_to(home)}
        projects.update(scan_projects(home, cancelled))
        extra = active or workspace
        if (
            not extra.is_relative_to(home)
            and not home.is_relative_to(extra)
            and _discoverable(extra, home)
        ):
            projects.update(scan_projects(extra, cancelled))
    if active and _discoverable(active, home):
        projects.add(active)
    ordered = sorted(projects, key=lambda p: (p.name.casefold(), str(p)))
    saved = True
    if projects != cached and not cancelled.is_set():
        try:
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_yaml(cache, json.dumps([str(p) for p in ordered]))
        except OSError:
            saved = False
    if active and active not in projects:
        ordered.insert(0, active)
    return ordered, saved
