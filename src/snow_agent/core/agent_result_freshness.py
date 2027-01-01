"""Compare historical tool results using later paired observations only."""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from itertools import groupby

from .agent_ignore import glob_regex
from .agent_shell import DEFAULT_BASH_TIMEOUT_SECONDS
from .agent_tool_schemas import MAX_READ_LINES

OBSERVED_TOOLS = frozenset({"Read", "Edit", "Write", "Glob", "Grep", "Bash", "WebSearch"})
# An incomplete page can still contain complete lines. Treat an explicit
# line/read-budget cutoff as ambiguous when comparing its body.
_PAGE_END = "File continues beyond the returned window."


@dataclass(frozen=True)
class Observation:
    index: int
    name: str
    args: dict
    data: dict


@dataclass(frozen=True)
class StaleResult:
    facts: tuple[str, ...]
    # None reuses the usual excerpt, especially the failure diagnostics for Bash.
    retained: str | None = None
    representative: int | None = None


@dataclass(frozen=True)
class FileChange:
    index: int
    action: str
    lines: tuple[str, ...] = ()
    old: str = ""
    new: str = ""
    replacements: int = 0
    confirmation: int | None = None


@dataclass(frozen=True)
class ReadPage:
    path: str
    start: int
    lines: tuple[str, ...]
    eof: int | None


@dataclass(frozen=True)
class ImageRead:
    path: str
    width: int
    height: int
    size_bytes: int


def _path(value: object) -> str | None:
    # Tool outputs use workspace-relative or absolute display paths. Inferences
    # must not resolve a stored path against today's filesystem or aliases.
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("//")
        or "\x00" in value
        or "\n" in value
        or ".." in value.split("/")
        or posixpath.normpath(value) != value
        or value in {".", "/"}
    ):
        return None
    return value


def _read_page(data: dict) -> ReadPage | None:
    path, start, rows = _path(data.get("path")), data.get("start_line"), data.get("lines")
    if (
        path is None
        or type(start) is not int
        or start < 1
        or not isinstance(rows, list)
        or type(data.get("truncated")) is not bool
    ):
        return None
    if any(
        not isinstance(row, dict)
        or type(row.get("line")) is not int
        or row["line"] != start + i
        or not isinstance(row.get("text"), str)
        or "\n" in row["text"]
        for i, row in enumerate(rows)
    ):
        return None
    if data.get("truncated") is True and (
        data.get("next") != start + len(rows) or data.get("note", _PAGE_END) != _PAGE_END
    ):
        return None
    total = data.get("total_lines")
    eof = total if data.get("truncated") is False and type(total) is int else None
    if eof is not None and (eof < 0 or (rows and eof != start + len(rows) - 1)):
        return None
    if not rows and eof is None:
        return None
    return ReadPage(path, start, tuple(row["text"] for row in rows), eof)


def _read_image(data: dict) -> ImageRead | None:
    path = _path(data.get("path"))
    width, height, size = data.get("width"), data.get("height"), data.get("bytes")
    if (
        path is None
        or data.get("media_type") not in ("image/png", "image/jpeg")
        or "lines" in data
        or type(width) is not int
        or width < 1
        or type(height) is not int
        or height < 1
        or type(size) is not int
        or size < 1
    ):
        return None
    return ImageRead(path, width, height, size)


def _file_lines(text: str) -> tuple[str, ...]:
    lines = text.split("\n")
    # Read strips CR only when it was followed by LF.
    complete = tuple(line.removesuffix("\r") for line in lines[:-1])
    return (*complete, lines[-1]) if lines[-1] else complete


def _missing_path(error: object) -> str | None:
    if not isinstance(error, dict) or error.get("code") != "not_found":
        return None
    message = error.get("message")
    if not isinstance(message, str) or not message.startswith("File not found: "):
        return None
    # The direct Read tool reports the resolved display path with repr().
    literal = message.removeprefix("File not found: ").partition(". Did you mean:")[0]
    try:
        return _path(ast.literal_eval(literal.removesuffix(".")))
    except (ValueError, SyntaxError):
        return None


def _write_change(item: Observation) -> FileChange | None:
    content, change = item.args.get("content"), item.data.get("change")
    if not isinstance(content, str) or change not in ("created", "modified"):
        return None
    size = item.data.get("bytes")
    if type(size) is not int or size != len(content.encode("utf-8")):
        return None
    return FileChange(
        item.index,
        "created by Write" if change == "created" else "overwritten by Write",
        _file_lines(content),
    )


def _edit_change(item: Observation) -> FileChange | None:
    old, new, count = (
        item.args.get("old_string"),
        item.args.get("new_string"),
        item.data.get("replacements"),
    )
    if (
        item.data.get("change") != "modified"
        or not isinstance(old, str)
        or not old
        or not isinstance(new, str)
        or old == new
        or type(count) is not int
        or count < 1
        or (count > 1 and item.args.get("replace_all") is not True)
    ):
        return None
    return FileChange(
        item.index,
        "edited",
        old=old.replace("\r\n", "\n"),
        new=new.replace("\r\n", "\n"),
        replacements=count,
    )


def _edit_lines(lines: tuple[str, ...], change: FileChange) -> set[int]:
    """Line positions proved to intersect this Edit in a contiguous old page."""
    old = "\n".join(lines)
    if (
        change.old == change.new
        or change.old not in old
        or old.count(change.old) > change.replacements
    ):
        return set()
    updated = old.replace(change.old, change.new)
    if change.old.count("\n") == change.new.count("\n"):
        return {
            i
            for i, (before, after) in enumerate(zip(lines, updated.split("\n"), strict=True))
            if before != after
        }
    breaks = [index for index, char in enumerate(old) if char == "\n"]
    affected = set()
    start = 0
    while (match := old.find(change.old, start)) >= 0:
        start = match + len(change.old)
        first, last = bisect_right(breaks, match - 1), bisect_right(breaks, start - 1)
        affected.update(range(first, last + 1))
    return affected


def _line_ranges(lines: list[int]) -> str:
    first = last = lines[0]
    spans = []
    for number in lines[1:]:
        if number != last + 1:
            spans.append(str(first) if first == last else f"{first}-{last}")
            first = number
        last = number
    spans.append(str(first) if first == last else f"{first}-{last}")
    return ", ".join(spans)


def _same_range(item: Observation, page: ReadPage) -> tuple:
    return (page.path, page.start, item.args.get("limit", MAX_READ_LINES))


def _complete_listing(data: dict) -> bool:
    return data.get("truncated") is False


def _listing_key(item: Observation) -> str:
    args = item.args.copy()
    if args.get("path") == ".":
        args.pop("path")
    for flag in ("hidden", "ignore_case", "literal", "files_only"):
        if args.get(flag) is False:
            args.pop(flag)
    return json.dumps((item.name, args), ensure_ascii=True, sort_keys=True)


def _listing_content(item: Observation) -> tuple | None:
    if item.name == "Glob":
        paths = item.data.get("paths")
        return tuple(paths) if isinstance(paths, list) and all(_path(p) for p in paths) else None
    files, rows = item.data.get("files"), item.data.get("matches")
    if isinstance(files, list) and isinstance(rows, list) and all(_path(p) for p in files):
        if not (files and rows) and all(
            isinstance(row, dict)
            and _path(row.get("path"))
            and type(row.get("line")) is int
            and row["line"] > 0
            and isinstance(row.get("text"), str)
            and "\n" not in row["text"]
            for row in rows
        ):
            return tuple(files), tuple((r["path"], r["line"], r["text"]) for r in rows)
    return None


def literal_argv(args: dict) -> tuple[str, ...]:
    command = args.get("command")
    # Only a single literal invocation. Shell composition, redirects, expansion,
    # assignments and wrappers cannot establish tool identity here.
    if not isinstance(command, str) or re.search(r"[\n\r;&|<>$`\\*?\[\]{}~#!()]", command):
        return ()
    try:
        return tuple(shlex.split(command))
    except ValueError:
        return ()


def _exit_code(data: dict) -> int | None:
    if (
        data.get("backgrounded")
        or data.get("timed_out", False) is not False
        or type(data.get("exit_code")) is not int
        or not isinstance(data.get("stdout", ""), str)
        or not isinstance(data.get("stderr", ""), str)
    ):
        return None
    return data["exit_code"]


def bash_kind(argv: tuple[str, ...]) -> str | None:
    if not argv or any(
        arg.split("=", 1)[0]
        in {
            "--fix",
            "--fix-only",
            "--unsafe-fixes",
            "--update-snapshots",
            "-h",
            "--help",
            "--version",
            "--collect-only",
            "--dry-run",
        }
        for arg in argv[1:]
    ):
        return None
    git = argv[1:] if argv[0] == "git" else ()
    if git[:1] == ("--no-pager",):
        git = git[1:]
    if git[:1] == ("-C",):
        git = git[2:]
    if git[:1] in (("status",), ("diff",)):
        # Exclude modes that apply patches, delegate to external helpers, or
        # ask for the status of arbitrary endpoints outside this invocation.
        if any(
            arg.split("=", 1)[0] in {"--no-index", "--ext-diff", "--textconv", "--output"}
            for arg in git[1:]
        ):
            return None
        return "workspace snapshot"
    if argv[:2] == ("uv", "run"):
        argv = argv[2:]
    if len(argv) >= 3 and argv[0] in {"python", "python3"} and argv[1] == "-m":
        if argv[2] not in {"pytest", "unittest", "mypy", "ruff"}:
            return None
        argv = argv[2:]
    if not argv:
        return None
    if (
        argv[0] in {"pytest", "unittest", "mypy"}
        or argv[:2] in {("ruff", "check"), ("npm", "test"), ("cargo", "test"), ("go", "test")}
        or argv in {("make", "test"), ("make", "check"), ("make", "lint")}
        or argv in {("npm", "run", "test"), ("npm", "run", "lint"), ("npm", "run", "typecheck")}
    ):
        return "test or check run"
    return None


def _bash_key(item: Observation, argv: tuple[str, ...]) -> str:
    args = {**item.args, "command": argv}
    args.setdefault("timeout", DEFAULT_BASH_TIMEOUT_SECONDS)
    args.setdefault("background", False)
    if args.get("workdir") == ".":
        args.pop("workdir")
    return json.dumps(args, ensure_ascii=True, sort_keys=True)


def _command_path(value: str) -> str | None:
    if ".." in value.split("/") or value.startswith("//"):
        return None
    return _path(posixpath.normpath(value))


def _removed_by_command(
    item: Observation,
    argv: tuple[str, ...],
) -> tuple[str, str | None] | None:
    # A successful literal single-source removal/move establishes that source
    # path's historical membership. The destination of mv may be a directory.
    if _exit_code(item.data) != 0:
        return None
    if argv[:1] == ("git",):
        argv = argv[1:]
    if len(argv) < 2 or argv[0] not in {"rm", "mv"}:
        return None
    operands = argv[2:] if argv[1] == "--" else argv[1:]
    if any(p.startswith("-") for p in operands):
        return None
    action = argv[0]
    if len(operands) != (1 if action == "rm" else 2) or not all(_command_path(p) for p in operands):
        return None
    workdir = item.args.get("workdir", ".")
    if not isinstance(workdir, str) or (workdir != "." and _command_path(workdir) is None):
        return None
    path = posixpath.normpath(posixpath.join(workdir, operands[0]))
    target = posixpath.normpath(posixpath.join(workdir, operands[1])) if action == "mv" else None
    if target in {path, posixpath.dirname(path) or "."}:
        return None
    return path, target


def _glob_scope(item: Observation):
    base, pattern = item.args.get("path", "."), item.args.get("pattern")
    if (
        (base != "." and _path(base) is None)
        or not isinstance(pattern, str)
        or (
            not pattern
            or pattern.startswith("/")
            or "\x00" in pattern
            or ".." in pattern.split("/")
        )
    ):
        return None
    pieces = pattern.removeprefix("./").split("/")
    hidden = item.args.get("hidden") is True or any(p.startswith(".") and p != "." for p in pieces)
    # Limit lookup to the known literal root of the expression, using the
    # same wildcard matcher as the search. Ignore rules are not in history.
    wildcard = next(
        (i for i, piece in enumerate(pieces) if any(c in piece for c in "*?[")), len(pieces) - 1
    )
    directory = posixpath.normpath(posixpath.join(base, *pieces[:wildcard]))
    return directory, hidden, glob_regex("/".join(pieces[wildcard:]))


def _keep_glob_paths(paths: tuple[str, ...]) -> str:
    """Retain every unaffected path, sharing consecutive directory prefixes."""
    groups = []
    for directory, same_directory in groupby(paths, key=posixpath.dirname):
        entries = tuple(same_directory)
        full = "\n".join(entries)
        if directory and len(entries) > 1:
            relative = "\n".join(posixpath.basename(path) for path in entries)
            grouped = f"Entries under {directory.rstrip('/')}/:\n{relative}"
            if len(grouped) < len(full):
                full = grouped
        groups.append(full)
    return "Other recorded paths:\n" + "\n".join(groups) if groups else ""


class Freshness:
    """Reverse scan. Keys preserve scope, and references always point forward."""

    def __init__(self, cancelled: Callable[[], bool]) -> None:
        self.cancelled = cancelled
        self.reads: dict[tuple, tuple[int, ReadPage, bool]] = {}
        self.image_reads: dict[str, tuple[int, ImageRead]] = {}
        self.listings: dict[str, tuple[Observation, tuple, bool]] = {}
        self.bash: dict[str, Observation] = {}
        self.overwrites: dict[str, FileChange] = {}
        self.edits: dict[str, dict[str, FileChange]] = {}
        self.membership: dict[str, FileChange] = {}
        self.creations: dict[str, dict[str, FileChange]] = {}
        self.present: dict[str, int] = {}

    def missing(self, index: int, name: str, error: object) -> None:
        path = _missing_path(error) if name == "Read" else None
        if path is not None:
            self.membership.setdefault(path, FileChange(index, "reported missing by Read"))

    def inspect(self, item: Observation) -> StaleResult | None:
        if item.name == "Read":
            return self._read(item)
        if item.name in {"Glob", "Grep"}:
            return self._search(item)
        if item.name == "Bash":
            return self._bash(item)
        path = _path(item.data.get("path"))
        if path is not None and item.name in {"Write", "Edit"}:
            self._mutation(item, path)
        return None

    def _mutation(self, item: Observation, path: str) -> None:
        if item.name == "Edit":
            change = _edit_change(item)
            if change is not None:
                # An identical anchor has the same scope. Keep its latest
                # observation instead of comparing the same text repeatedly.
                self.edits.setdefault(path, {}).setdefault(change.old, change)
                self.present.setdefault(path, item.index)
            return
        change = _write_change(item)
        if change is None:
            return
        self.overwrites.setdefault(path, change)
        self.present.setdefault(path, item.index)
        if change.action == "created by Write":
            actual = self.membership.setdefault(path, change)
            if actual is change:
                self._creation(path, change)

    def _creation(self, path: str, change: FileChange) -> None:
        directory = posixpath.dirname(path) or "."
        while True:
            self.creations.setdefault(directory, {}).setdefault(path, change)
            parent = posixpath.dirname(directory) or "."
            if directory == parent:
                break
            directory = parent

    def _read(self, item: Observation) -> StaleResult | None:
        page = _read_page(item.data)
        if page is None:
            image = _read_image(item.data)
            if image is None:
                return None
            return self._read_image(item, image)
        self.present.setdefault(page.path, item.index)
        key = _same_range(item, page)
        newer = self.reads.get(key)
        sources: list[tuple[int, FileChange | ReadPage]] = [*self._file_changes(page.path)]
        if newer is not None and newer[2]:
            sources.append((newer[0], newer[1]))
        hits: dict[int, tuple[int, str]] = {}
        verified: set[int] = set()
        for index, later in sorted(sources, key=lambda fact: fact[0], reverse=True):
            if isinstance(later, ReadPage):
                for offset, text in enumerate(page.lines):
                    if offset < len(later.lines) or later.eof is not None:
                        if offset >= len(later.lines) or text != later.lines[offset]:
                            hits.setdefault(
                                offset, (index, "same Read range returned different content")
                            )
                        verified.add(offset)
            elif later.old:
                for offset in _edit_lines(page.lines, later) - verified:
                    hits.setdefault(offset, (index, "a successful Edit changed this text"))
            else:
                for offset, text in enumerate(page.lines):
                    line = page.start + offset - 1
                    if offset not in verified and (
                        line >= len(later.lines) or text != later.lines[line]
                    ):
                        hits.setdefault(offset, (index, f"file {later.action}"))
                    verified.add(offset)
        self.reads.setdefault(key, (item.index, page, not hits))
        if not hits:
            return None
        by_fact: dict[tuple[int, str], list[int]] = {}
        for i, fact in sorted(hits.items()):
            by_fact.setdefault(fact, []).append(page.start + i)
        details = [
            f"Stored line(s) {_line_ranges(numbers)} superseded: {reason} [msg:{index}]."
            for (index, reason), numbers in by_fact.items()
        ]
        kept = "\n".join(
            f"{page.start + i}: {text}" for i, text in enumerate(page.lines) if i not in hits
        )
        if kept:
            kept = "Other recorded lines (original numbering):\n" + kept
        representative = (
            newer[0] if newer and any(i == newer[0] for i, _ in hits.values()) else None
        )
        return StaleResult(tuple(details), kept, representative)

    def _read_image(self, item: Observation, image: ImageRead) -> StaleResult | None:
        self.present.setdefault(image.path, item.index)
        newer = self.image_reads.get(image.path)
        self.image_reads.setdefault(image.path, (item.index, image))
        if newer is not None:
            newer_index, newer_image = newer
            if newer_image != image:
                fact = (
                    f"Same image path was re-read with updated content [msg:{newer_index}]."
                )
            else:
                fact = f"Same image path was read again later [msg:{newer_index}]."
            return StaleResult((fact,), "")
        absent = self._absent(image.path, item.index)
        if absent is not None:
            return StaleResult((f"{image.path} was {absent.action} [msg:{absent.index}].",), "")
        return None

    def _file_changes(self, path: str) -> list[tuple[int, FileChange]]:
        overwrite = self.overwrites.get(path)
        # The full replacement is stronger than any partial edit before it.
        edits = []
        for edit in self.edits.get(path, {}).values():
            if self.cancelled():
                return []
            if overwrite is None or edit.index > overwrite.index:
                edits.append((edit.index, edit))
        return edits if overwrite is None else [*edits, (overwrite.index, overwrite)]

    def _search(self, item: Observation) -> StaleResult | None:
        content = _listing_content(item)
        if content is None:
            return None
        paths = content if item.name == "Glob" else content[0] or (row[0] for row in content[1])
        for path in paths:
            self.present.setdefault(path, item.index)
        key = _listing_key(item)
        latest, current, valid = self.listings.get(key, (item, content, False))
        if valid and current != content:
            return StaleResult(
                (f"Same {item.name} search returned an updated result [msg:{latest.index}].",),
                "",
                latest.index,
            )
        compared_at = latest.index if valid else item.index
        if item.name == "Glob":
            stale = self._glob(item, content, compared_at)
        else:
            stale = self._grep(*content, compared_at, complete=_complete_listing(item.data))
        self.listings.setdefault(
            key, (item, content, _complete_listing(item.data) and stale is None)
        )
        return stale

    def _absent(self, path: str, after: int) -> FileChange | None:
        change = self.membership.get(path)
        if (
            change is not None
            and change.action != "created by Write"
            and change.index > max(after, self.present.get(path, -1))
        ):
            return change
        return None

    def _glob(self, item: Observation, paths: tuple, after: int) -> StaleResult | None:
        removed = {
            path: change for path in paths if (change := self._absent(path, after)) is not None
        }
        facts = [
            f"{path} was {change.action} [msg:{change.index}]." for path, change in removed.items()
        ]
        scope = _glob_scope(item)
        if scope is not None:
            directory, hidden, match = scope
            prefix = "" if directory == "." else directory.rstrip("/") + "/"
            seen = set(paths)
            additions = 0
            for path, change in self.creations.get(directory, {}).items():
                if self.cancelled():
                    return None
                relative = path.removeprefix(prefix)
                if (
                    change.index > after
                    and path not in seen
                    and path.startswith(prefix)
                    and self._absent(path, change.index) is None
                    and match.fullmatch(relative)
                    and (hidden or not any(part.startswith(".") for part in relative.split("/")))
                ):
                    if change.confirmation is not None:
                        fact = (
                            f"{path} was observed in [msg:{change.confirmation}] following a move "
                            f"[msg:{change.index}] after this listing."
                        )
                    else:
                        fact = (
                            f"{path} was {change.action} after this listing [msg:{change.index}]."
                        )
                    facts.append(fact)
                    additions += 1
                    if additions == 3:
                        break
            if additions:
                facts.append("Refresh Glob to check inclusion.")
        if not facts:
            return None
        kept = _keep_glob_paths(tuple(path for path in paths if path not in removed))
        return StaleResult(tuple(facts), kept)

    def _grep(self, files: tuple, rows: tuple, after: int, *, complete: bool) -> StaleResult | None:
        kept = []
        changed: dict[tuple[str, int, str], int] = {}
        if files:
            groups = ((path, ((None, ""),)) for path in files)
        else:
            # Only adjacent reported lines can locate a multi-line Edit.
            grouped = groupby(enumerate(rows), key=lambda pair: (pair[1][0], pair[1][1] - pair[0]))
            groups = (
                (path, tuple((row[1], row[2]) for _, row in batch)) for (path, _), batch in grouped
            )
        for path, group in groups:
            proofs = self._grep_changes(path, group, after, complete)
            for offset, (line, text) in enumerate(group):
                proof = proofs.get(offset)
                if proof is None:
                    kept.append(path if line is None else f"{path}:{line}: {text}")
                else:
                    key = path, proof.index, proof.action
                    changed[key] = changed.get(key, 0) + 1
        if not changed:
            return None
        noun = "historical file hit" if files else "historical match"
        facts = tuple(
            f"{path}: {count} {noun}{'s need' if count != 1 else ' needs'} rechecking after "
            f"the file was {action} [msg:{index}]."
            for (path, index, action), count in changed.items()
        )
        return StaleResult(
            facts, "Other recorded hits (original numbering):\n" + "\n".join(kept) if kept else ""
        )

    def _grep_changes(
        self, path: str, rows: tuple, after: int, complete: bool
    ) -> dict[int, FileChange]:
        membership = self._absent(path, after)
        if membership is not None:
            return dict.fromkeys(range(len(rows)), membership)
        proofs = {}
        for index, change in self._file_changes(path):
            if index <= after:
                continue
            if rows[0][0] is None:
                return {0: change}
            if change.old:
                if "\n" in change.old and not complete:
                    continue
                affected = _edit_lines(tuple(text for _, text in rows), change)
            else:
                # Grep may have stored only a prefix of a long matching line.
                affected = {
                    i
                    for i, (line, text) in enumerate(rows)
                    if line > len(change.lines)
                    or (
                        change.lines[line - 1] != text
                        if complete
                        else not change.lines[line - 1].startswith(text)
                    )
                }
            for i in affected:
                proofs.setdefault(i, change)
        return proofs

    def _bash(self, item: Observation) -> StaleResult | None:
        argv = literal_argv(item.args)
        removed = _removed_by_command(item, argv)
        if removed is not None:
            path, target = removed
            action = "removed" if target is None else "moved from this path"
            self.membership.setdefault(path, FileChange(item.index, action))
            if target is not None and (witness := self.present.get(target, -1)) > item.index:
                self._creation(
                    target,
                    FileChange(item.index, "observed following a move", confirmation=witness),
                )
        kind, code = bash_kind(argv), _exit_code(item.data)
        if kind is None or code not in ({0} if kind == "workspace snapshot" else {0, 1}):
            return None
        key = _bash_key(item, argv)
        newer = self.bash.setdefault(key, item)
        if newer.index == item.index or newer.data.get("truncated") is not False:
            return None
        if code:
            fact = f"Earlier {kind} failed (exit {code}); rerun exited {newer.data['exit_code']}"
            retained = None
        else:
            fact = f"Earlier {kind} superseded by rerun (exit {newer.data['exit_code']})"
            retained = ""
        return StaleResult((f"{fact} [msg:{newer.index}].",), retained, newer.index)
