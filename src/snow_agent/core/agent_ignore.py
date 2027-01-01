"""Gitignore-style ignore rules for the built-in agent's file discovery.

Glob and Grep list files with the same exclusions ``git status`` applies, so
dependency and build directories, caches and other ignored trees neither
drown a listing nor slow a search down. The rules come from ``.gitignore``
files read while walking (each directory's file governs its subtree, deeper
files winning over shallower ones) and from ``.git/info/exclude``; when the
workspace sits inside a repository, the ``.gitignore`` files of the
directories above it up to the repository root apply as well. A global
excludes file (``core.excludesFile``) is not read. No ``git`` process is
involved, so the rules also hold in a directory that is not a repository.

Pattern semantics follow gitignore(5): a ``#`` comment, ``!`` negation, a
trailing ``/`` for directories only, a ``/`` inside the pattern anchoring it
to the rule file's directory, ``*`` / ``?`` / ``[...]`` within one path
segment and ``**`` across segments. The last matching pattern decides.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

from .agent_tool_cancel import tool_cancelled

#: Largest ignore file read; a bigger one is skipped like an unreadable one.
MAX_IGNORE_FILE_BYTES = 256 * 1024

#: Directory levels scanned upwards for the repository root.
MAX_ANCESTOR_LEVELS = 64

_TRAILING_SPACE = re.compile(r"(?<!\\)\s+$")


def _closing_brace(segment: str, start: int) -> int:
    """Index of the ``}`` closing the ``{`` at ``start``, or ``-1``."""
    depth = 0
    for index in range(start, len(segment)):
        if segment[index] == "{":
            depth += 1
        elif segment[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _alternatives(body: str) -> list[str]:
    """Top-level comma-separated options of a ``{...}`` group."""
    options: list[str] = []
    current: list[str] = []
    depth = 0
    for char in body:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if char == "," and depth == 0:
            options.append("".join(current))
            current = []
        else:
            current.append(char)
    options.append("".join(current))
    return options


def _split(pattern: str) -> list[str]:
    """Split a glob at the ``/`` separators outside ``{...}`` and ``[...]``."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_class = False
    for char in pattern:
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        if char == "/" and not depth and not in_class:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _segment_regex(segment: str) -> str:
    """Translate one glob segment: ``*``, ``?``, ``[abc]`` and ``{ts,tsx}``."""
    out: list[str] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "\\" and index + 1 < len(segment):
            out.append(re.escape(segment[index + 1]))
            index += 2
        elif char == "[":
            end = segment.find("]", index + 1)
            if end > index + 1:
                body = segment[index : end + 1]
                out.append("[^" + body[2:] if body.startswith("[!") else body)
                index = end + 1
            else:
                out.append(re.escape(char))
                index += 1
        elif char == "{":
            end = _closing_brace(segment, index)
            if end > index:
                inner = "|".join(
                    _segment_regex(option) for option in _alternatives(segment[index + 1 : end])
                )
                out.append(f"(?:{inner})")
                index = end + 1
            else:
                out.append(re.escape(char))
                index += 1
        else:
            out.append(re.escape(char))
            index += 1
    return "".join(out)


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Anchored regex of a path glob.

    ``*`` and ``?`` stay within one path segment; a whole ``**`` segment
    matches zero or more whole segments, so 'a/**/b' also matches 'a/b' and a
    final '**' matches everything below; ``[abc]`` and ``{ts,tsx}`` work as
    in gitignore.
    """
    pieces: list[str] = []
    segments = _split(pattern)
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            pieces.append(".*" if last else r"(?:(?:[^/]+/)+)?")
            if not last:
                continue  # the group consumes its own separators
        else:
            pieces.append(_segment_regex(segment))
            if not last:
                pieces.append("/")
    return re.compile("^" + "".join(pieces) + "$")


class _Rule:
    """One compiled gitignore line."""

    __slots__ = ("anchored", "dir_only", "negated", "pattern")

    def __init__(self, line: str) -> None:
        self.negated = line.startswith("!")
        if self.negated:
            line = line[1:]
        elif line.startswith(("\\!", "\\#")):
            line = line[1:]  # an escaped leading "!" or "#" is a literal
        self.dir_only = line.endswith("/")
        line = line.rstrip("/")
        self.anchored = "/" in line
        if line.startswith("/"):
            line = line.lstrip("/")  # a leading slash only anchors the pattern
        self.pattern = glob_regex(line)


def _parse(text: str) -> list[_Rule]:
    rules: list[_Rule] = []
    for raw in text.splitlines():
        line = _TRAILING_SPACE.sub("", raw)
        if not line or line.startswith("#") or not line.strip("/"):
            continue
        try:
            rules.append(_Rule(line))
        except re.error:
            continue  # a malformed pattern ignores nothing
    return rules


class IgnoreFile:
    """The rules of one ignore file and where its directory sits."""

    __slots__ = ("_prefix", "_rules", "_strip")

    def __init__(self, rules: list[_Rule], prefix: tuple[str, ...], strip: int) -> None:
        self._rules = rules
        self._prefix = prefix  # components from a directory above the workspace down to it
        self._strip = strip  # components of a workspace-relative path that lead to this directory

    def match(self, parts: tuple[str, ...], is_dir: bool) -> bool | None:
        """``True`` / ``False`` when the last matching pattern of this file
        excludes / re-includes the path, ``None`` when no pattern matches.

        ``parts`` are the path components relative to the workspace; an
        anchored pattern is matched against the path relative to this file's
        directory, any other against the final component alone.
        """
        name = parts[-1]
        if self._prefix:
            target = "/".join(self._prefix + parts)
        else:
            target = "/".join(parts[self._strip :])
        verdict: bool | None = None
        for rule in self._rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.pattern.fullmatch(target if rule.anchored else name):
                verdict = not rule.negated
        return verdict


def _relative(base: Path, path: Path) -> tuple[str, ...]:
    """Components of ``path`` below ``base``; empty when it lies outside it."""
    try:
        return path.relative_to(base).parts
    except ValueError:
        return ()


class IgnoreRules:
    """The ignore files in effect inside one directory, shallowest first."""

    def __init__(self, files: tuple[IgnoreFile, ...]) -> None:
        self._files = files

    @classmethod
    def for_directory(cls, workspace: Path, directory: Path) -> IgnoreRules:
        """Rules in effect inside ``directory``.

        When the workspace lies in a repository these are ``.git/info/exclude``
        and the ``.gitignore`` files from the repository root down to
        ``directory``; otherwise only the ``.gitignore`` files from the
        workspace down. A directory outside the workspace gets the
        workspace's own rules alone.
        """
        start = workspace
        if directory == workspace or _relative(workspace, directory):
            start = cls._repository_root(workspace) or workspace
        files: list[IgnoreFile | None] = []
        if (start / ".git").is_dir():
            files.append(
                cls._read(start / ".git" / "info" / "exclude", _relative(start, workspace), 0)
            )
        down = _relative(start, directory)
        for depth in range(len(down) + 1):
            current = start.joinpath(*down[:depth])
            below = _relative(workspace, current)
            above = () if below or current == workspace else _relative(current, workspace)
            files.append(cls._read(current / ".gitignore", above, len(below)))
        return cls(tuple(file for file in files if file is not None))

    def enter(self, directory: Path, workspace: Path) -> IgnoreRules:
        """The rules one level deeper, with ``directory/.gitignore`` applied."""
        file = self._read(directory / ".gitignore", (), len(_relative(workspace, directory)))
        return self if file is None else IgnoreRules(self._files + (file,))

    def ignored(self, parts: tuple[str, ...], is_dir: bool) -> bool:
        """Whether a path is excluded; the deepest file with a match decides."""
        for file in reversed(self._files):
            verdict = file.match(parts, is_dir)
            if verdict is not None:
                return verdict
        return False

    @staticmethod
    def _read(path: Path, prefix: tuple[str, ...], strip: int) -> IgnoreFile | None:
        try:
            if not path.is_file() or path.stat().st_size > MAX_IGNORE_FILE_BYTES:
                return None
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        rules = _parse(text)
        return IgnoreFile(rules, prefix, strip) if rules else None

    @staticmethod
    def _repository_root(workspace: Path) -> Path | None:
        """The nearest directory at or above the workspace that holds ``.git``."""
        current = workspace
        for _ in range(MAX_ANCESTOR_LEVELS):
            if (current / ".git").exists():
                return current
            if current.parent == current:
                return None
            current = current.parent
        return None


def iter_files(
    base: Path, workspace: Path, *, hidden: bool = False, exclude: Path | None = None,
) -> Iterator[tuple[Path, tuple[str, ...]]]:
    """Yield regular files in path order, honoring ignore rules and symlinks.

    Directory identities prevent loops and .git is never traversed. An
    internal output directory can be excluded while searching its ancestors.
    """
    if ".git" in map(os.path.normcase, base.parts):
        return
    visited: set[tuple[int, int]] = set()

    def children(directory: Path, rules: IgnoreRules, parts: tuple[str, ...]) -> Iterator[
        tuple[str, Path, tuple[str, ...], bool]
    ]:
        try:
            marker = os.stat(directory)
            identity = (marker.st_dev, marker.st_ino)
            if identity in visited:
                return
            visited.add(identity)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if tool_cancelled():
                        return
                    name = entry.name
                    if os.path.normcase(name) == ".git" or (not hidden and name.startswith(".")):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                        if not is_dir and not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    child = parts + (name,)
                    if rules.ignored(child, is_dir):
                        continue
                    path = Path(entry.path)
                    if is_dir and exclude is not None and (
                        path == exclude or (entry.is_symlink() and path.resolve() == exclude)
                    ):
                        continue
                    yield name + ("/" if is_dir else ""), path, child, is_dir
        except OSError:
            return

    def ordered_children(directory: Path, rules: IgnoreRules, parts: tuple[str, ...]):
        return iter(sorted(children(directory, rules, parts), key=lambda entry: entry[0]))

    rules = IgnoreRules.for_directory(workspace, base)
    stack = [(rules, ordered_children(base, rules, _relative(workspace, base)))]
    while stack and not tool_cancelled():
        rules, entries = stack[-1]
        entry = next(entries, None)
        if entry is None:
            stack.pop()
            continue
        _, path, child, is_dir = entry
        if is_dir:
            subsections = rules.enter(path, workspace)
            stack.append((subsections, ordered_children(path, subsections, child)))
        else:
            yield path, child


__all__ = [
    "IgnoreRules",
    "MAX_ANCESTOR_LEVELS",
    "MAX_IGNORE_FILE_BYTES",
    "glob_regex",
    "iter_files",
]
