"""Private subprocess for workspace discovery and Python regular expressions."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from .agent_ignore import glob_regex, iter_files
from .agent_tool_schemas import ToolFailure


def _emit(action: str, *record: Any) -> None:
    print(json.dumps((action, *record), separators=(",", ":")), flush=True)


def _display(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()


def _source_lines(handle: BinaryIO) -> Iterator[str]:
    for raw in handle:
        text = raw.decode("utf-8")
        yield text[:-1].removesuffix("\r") if text.endswith("\n") else text


def _scan(
    lines: Iterable[str], regex: re.Pattern[str], display: str,
    *, files_only: bool, text_limit: int,
) -> None:
    for number, line in enumerate(lines, 1):
        match = regex.search(line)
        if match is None:
            continue
        if files_only:
            _emit("row", display)
            return
        preview = line
        if len(line) > text_limit:
            start = 0 if match.end() <= text_limit else max(0, match.start() - text_limit // 4)
            preview = ("…" if start else "") + line[start:start + text_limit]
            if start + text_limit < len(line):
                preview += "…"
        _emit("row", display, number, preview)


def _search(request: dict[str, Any]) -> None:
    root, base = Path(request["root"]), Path(request["base"])
    output = Path(request["output_directory"])
    exclude = output if not base.is_relative_to(output) else None
    kind = request["kind"]
    pattern = request["pattern"]
    if kind == "glob":
        matcher = glob_regex(pattern)
        for candidate, _parts in iter_files(base, root, hidden=request["hidden"], exclude=exclude):
            if matcher.fullmatch(candidate.relative_to(base).as_posix()):
                _emit("row", _display(root, candidate))
        return

    try:
        regex = re.compile(
            re.escape(pattern) if request["literal"] else pattern,
            re.IGNORECASE if request["ignore_case"] else 0,
        )
    except (re.error, RecursionError) as err:
        raise ToolFailure(
            "invalid_regex",
            f"Invalid regular expression {pattern!r}: {err}. Fix the pattern,"
            " or set literal=true to search for exact text.",
        ) from err

    glob = request["glob"]
    scope = glob_regex(glob if "/" in glob else f"**/{glob}") if glob is not None else None
    single = request["single"]
    candidates = (base,) if single else (
        path for path, _parts in iter_files(base, root, hidden=True, exclude=exclude)
        if scope is None or scope.fullmatch(path.relative_to(base).as_posix())
    )
    history = None
    if request["history"] is not None:
        from .agent_buddy_context import BuddyHistoryView
        from .agent_session_store import SessionStore

        directory, session_id, count = request["history"]
        history = BuddyHistoryView(SessionStore(directory), session_id, count)

    for candidate in candidates:
        display = _display(root, candidate)
        projection = history.lines(candidate, 1) if history is not None else None
        try:
            if projection is not None:
                _scan(
                    projection, regex, display,
                    files_only=kind == "files", text_limit=request["text_limit"],
                )
                continue
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(candidate, flags), "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    continue
                _scan(
                    _source_lines(handle), regex, display,
                    files_only=kind == "files", text_limit=request["text_limit"],
                )
        except UnicodeDecodeError as err:
            if single:
                raise ToolFailure("not_utf8", f"File {display!r} is not valid UTF-8 text.") from err
            _emit("discard", display)
        except OSError as err:
            if single:
                raise ToolFailure("io_error", f"Cannot read {display!r}.") from err
            _emit("discard", display)


def main() -> int:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="ascii", newline="\n")
    try:
        _search(json.load(sys.stdin.buffer))
    except ToolFailure as err:
        _emit("error", err.code, err.message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
