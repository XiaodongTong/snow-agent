"""Which observed workspace paths git still reports as uncommitted."""

from __future__ import annotations

import os
import posixpath
import subprocess
import threading
from collections.abc import Iterable
from pathlib import Path

GIT_TIMEOUT_SECONDS = 10.0
PATHS_PER_STATUS = 200


class GitWorktree:
    """The repositories under one workspace root, seen through ``git status``.

    The root may sit inside a repository and contain further ones. Each
    directory is asked once for its place in its repository.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._places: dict[str, str | None] = {}  # Directory → path prefix inside its repository
        self._owners: dict[str, str] = {}  # Directory → nearest nested repository below the root

    def uncommitted(self, paths: Iterable[str]) -> set[str] | None:
        """The paths ``git status`` lists; ``None`` when git could not answer for all of them."""
        groups: dict[str, list[str]] = {}
        for path in paths:
            if path.startswith("/") or ".." in path.split("/"):
                continue  # Outside the workspace: no repository here lists it.
            groups.setdefault(self._owner(posixpath.dirname(path)), []).append(path)
        found: set[str] = set()
        for owner, members in groups.items():
            prefix = self._place(owner)
            if prefix is None:
                return None
            base = f"{owner}/" if owner else ""
            for start in range(0, len(members), PATHS_PER_STATUS):
                chunk = members[start : start + PATHS_PER_STATUS]
                listed = self._status(owner, [path[len(base) :] for path in chunk], prefix)
                if listed is None:
                    return None
                found.update(path for path in chunk if path[len(base) :] in listed)
        return found

    def _owner(self, directory: str) -> str:
        """The nested repository directory above ``directory``, or ``""`` for the root's own."""
        with self._lock:
            owner = self._owners.get(directory)
        if owner is None:
            current = directory
            owner = ""
            while current:
                if os.path.lexists(os.path.join(self._root, current, ".git")):
                    owner = current
                    break
                current = posixpath.dirname(current)
            with self._lock:
                owner = self._owners.setdefault(directory, owner)
        return owner

    def _place(self, directory: str) -> str | None:
        """Where ``directory`` sits inside its repository; ``None`` outside any."""
        with self._lock:
            if directory in self._places:
                return self._places[directory]
        output = self._git(directory, "rev-parse", "--show-prefix")
        prefix = None if output is None else output.decode("utf-8", "surrogateescape").strip("\n")
        with self._lock:
            # The root is asked again until it is a repository.
            if directory or prefix is not None:
                self._places[directory] = prefix
        return prefix

    def _status(self, directory: str, pathspecs: list[str], prefix: str) -> set[str] | None:
        """Repository entries for ``pathspecs`` as seen from ``directory``; ``None`` on failure."""
        output = self._git(
            directory, "status", "--porcelain=v1", "-z", "--untracked-files=all",
            "--", *pathspecs,
        )
        if output is None:
            return None
        listed: set[str] = set()
        items = output.split(b"\0")
        index = 0
        while index < len(items):
            entry = items[index]
            if entry:
                # A rename or copy is followed by the path it came from.
                index += 2 if b"R" in entry[:2] or b"C" in entry[:2] else 1
                path = entry[3:].decode("utf-8", "surrogateescape")
                if path.startswith(prefix):
                    listed.add(path[len(prefix) :])
            else:
                index += 1
        return listed

    def _git(self, directory: str, *args: str) -> bytes | None:
        try:
            proc = subprocess.run(
                ["git", "--literal-pathspecs", "--no-optional-locks",
                 "-C", os.path.join(self._root, directory), *args],
                capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout if proc.returncode == 0 else None
