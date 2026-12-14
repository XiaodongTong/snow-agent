"""Local Git working trees for the chat project picker."""

from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event

from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml

_SKIP = frozenset({
    ".Trash", ".cache", ".npm", ".docker", ".venv", ".vscode",
    "node_modules", "__pycache__",
})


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
                    elif entry.name not in _SKIP:
                        if directory == start and entry.name in {"Library", "Applications"}:
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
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
    projects = {p for p in cached if not cancelled.is_set() and is_project(p)}
    active = current_project(workspace)
    if refresh or not projects:
        projects = {p for p in projects if not p.is_relative_to(home)}
        projects.update(scan_projects(home, cancelled))
        extra = active or workspace
        if not extra.is_relative_to(home) and not home.is_relative_to(extra):
            projects.update(scan_projects(extra, cancelled))
    if active:
        projects.add(active)
    ordered = sorted(projects, key=lambda p: (p.name.casefold(), str(p)))
    if projects != cached and not cancelled.is_set():
        try:
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_yaml(cache, json.dumps([str(p) for p in ordered]))
        except OSError:
            return ordered, False
    return ordered, True
