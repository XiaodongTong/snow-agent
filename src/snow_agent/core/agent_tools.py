"""Workspace file tools for the built-in agent loop.

Implements the four first-phase tools the model may call during an agent
round - ``Glob``, ``Grep``, ``Read`` and ``Write`` - as one ``WorkspaceTools``
instance bound to a single workspace root. All paths are workspace-relative:
absolute paths, ``..`` escapes, symlink escapes and special files are
rejected, traversal never follows symlinks, and ``.git/``, ``.env`` /
``*.env`` entries plus the sensitive key files referenced by the current
model config are skipped by traversal and refused on direct access with
``sensitive_path``.

Tool failures are returned to the model as ``{"ok": False, "error": ...}``
result objects and never raised - only contract violations outside a tool
call (an invalid workspace root) raise ``SnowError``. Logging records the
tool name and the ok flag or error code only, never parameters, query text
or file contents.

Return-size caps are module constants; every capped result carries
``truncated: true`` plus a ``note`` naming the limit that hit:

- ``MAX_GLOB_ENTRIES`` paths per Glob (200)
- ``MAX_GREP_MATCHES`` matches per Grep (200)
- ``MAX_GREP_SCAN_BYTES`` scanned bytes per Grep file (512 KiB)
- ``MAX_GREP_TOTAL_SCAN_BYTES`` scanned bytes per Grep call (8 MiB)
- ``MAX_READ_LINES`` lines per Read window (2000; also the schema max for
  ``line_count`` and the default window)
- ``MAX_READ_BYTES`` returned bytes per Read (256 KiB)
- ``MAX_READ_SKIP_BYTES`` raw bytes one Read call reads while skipping ahead
  or reading past the window (8 MiB; deeper content returns a truncated
  marker instead of scanning the whole file)
- ``MAX_LINE_BYTES`` buffered bytes of one physical line (1 MiB; longer
  lines are delivered truncated with a marker and their remainder is
  skipped in raw byte space)
- ``MAX_WRITE_BYTES`` encoded content bytes per Write (256 KiB)
- ``MAX_MATCH_TEXT_CHARS`` characters kept per Grep match line (500; cut
  text is marked with an ellipsis)
"""

from __future__ import annotations

import codecs
import contextlib
import copy
import fnmatch
import os
import posixpath
import re
import stat
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from .errors import SnowError
from .logutil import log_event

#: Maximum number of paths returned by one Glob call.
MAX_GLOB_ENTRIES = 200
#: Maximum number of match objects returned by one Grep call.
MAX_GREP_MATCHES = 200
#: Maximum number of raw bytes scanned per file by Grep.
MAX_GREP_SCAN_BYTES = 512 * 1024
#: Maximum combined number of raw bytes scanned by one Grep call.
MAX_GREP_TOTAL_SCAN_BYTES = 8 * 1024 * 1024
#: Maximum number of lines returned by one Read call; also the schema max
#: for ``line_count`` and the default window when ``line_count`` is omitted.
MAX_READ_LINES = 2000
#: Maximum number of returned content bytes per Read call.
MAX_READ_BYTES = 256 * 1024
#: Maximum raw bytes one Read call reads from the file while skipping ahead
#: to ``start_line`` or reading past the returned window; content beyond the
#: budget returns a truncated marker instead of scanning the whole file.
MAX_READ_SKIP_BYTES = 8 * 1024 * 1024
#: Maximum buffered bytes of one physical line; longer lines are delivered
#: truncated (with a marker) and their remainder is skipped in raw byte
#: space instead of being buffered.
MAX_LINE_BYTES = 1024 * 1024
#: Maximum size in encoded bytes of one Write payload.
MAX_WRITE_BYTES = 256 * 1024
#: Maximum characters kept for one Grep match line; cut text gets an
#: ellipsis appended as its truncation marker.
MAX_MATCH_TEXT_CHARS = 500
#: Maximum length accepted for one path or glob pattern string.
MAX_PATH_LENGTH = 4096

_STREAM_CHUNK_BYTES = 64 * 1024


class _ToolFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _string_schema(description: str, *, max_length: int, min_length: int = 1) -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": min_length,
        "maxLength": max_length,
        "description": description,
    }


def _integer_schema(description: str, *, minimum: int, maximum: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": minimum,
        "maximum": maximum,
        "description": description,
    }


def _build_schemas() -> list[dict[str, Any]]:
    """The four tool schemas; descriptions teach workspace-relative usage."""
    return [
        {
            "type": "function",
            "name": "Glob",
            "description": (
                "List regular files in the workspace matching a glob pattern."
                " The pattern is workspace-relative (never absolute, no '..')"
                " and supports '*' within one path segment, '?' for one"
                " character and '**' for zero or more whole segments, e.g."
                " 'notes/**/*.md'. Returns sorted workspace-relative posix"
                " paths. Symlinks are never listed or followed; '.git/' and"
                " '.env'-style files are skipped. Results are capped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": _string_schema(
                        "Workspace-relative glob pattern, e.g. '**/*.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Grep",
            "description": (
                "Search literal text (exact substring, NOT a regex) inside"
                " UTF-8 text files whose workspace-relative path matches a"
                " glob pattern ('*', '?', '**' as in Glob). A pattern without"
                " '*' or '?' is treated as one exact file path. Returns"
                " matches with the relative path, 1-based line number and the"
                " matched line. '.git/', '.env', '*.env' and configured key"
                " files are skipped; scanning and match count are capped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": _string_schema(
                        "Literal text to search for (regex metacharacters are"
                        " matched literally).",
                        max_length=1024,
                    ),
                    "pattern": _string_schema(
                        "Workspace-relative glob filter, e.g. 'notes/*.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                },
                "required": ["query", "pattern"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Read",
            "description": (
                "Read a UTF-8 text file at a workspace-relative path. Lines"
                " are numbered from 1; use start_line and line_count (both"
                " optional) to read large files in segments. Returns the"
                " requested numbered lines and a truncated flag telling"
                " whether the file continues beyond the returned window."
                " Directories and non-UTF-8 files are rejected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": _string_schema(
                        "Workspace-relative file path, e.g. 'notes/a.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "start_line": _integer_schema(
                        "First line to return (1-based). Defaults to 1.",
                        minimum=1,
                        maximum=10_000_000,
                    ),
                    "line_count": _integer_schema(
                        f"Number of lines to return (up to {MAX_READ_LINES};"
                        " defaults to the maximum).",
                        minimum=1,
                        maximum=MAX_READ_LINES,
                    ),
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Write",
            "description": (
                "Create a NEW UTF-8 text file at a workspace-relative path."
                " The parent directory must already exist inside the"
                " workspace and the target must not exist: existing files are"
                " never overwritten or modified. Returns the created relative"
                f" path and its size in bytes (content capped at"
                f" {MAX_WRITE_BYTES} bytes)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": _string_schema(
                        "Workspace-relative target path, e.g. 'out/summary.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "content": _string_schema(
                        "Full text content of the new file (may be empty).",
                        max_length=MAX_WRITE_BYTES,
                        min_length=0,
                    ),
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    ]


_TOOL_SCHEMAS = _build_schemas()
_SCHEMA_BY_NAME = {schema["name"]: schema for schema in _TOOL_SCHEMAS}


def _validate_params(schema: dict[str, Any], params: object) -> None:
    """Check raw tool params against the schema; raise ``invalid_params``."""
    if not isinstance(params, dict):
        raise _ToolFailure("invalid_params", "Tool parameters must be a JSON object.")
    parameters = schema["parameters"]
    properties: dict[str, Any] = parameters["properties"]
    for key in params:
        if key not in properties:
            raise _ToolFailure("invalid_params", f"Unknown parameter {key!r}.")
    for key in parameters["required"]:
        if key not in params:
            raise _ToolFailure("invalid_params", f"Missing required parameter {key!r}.")
    for key, spec in properties.items():
        if key not in params:
            continue
        value = params[key]
        if spec["type"] == "string":
            if not isinstance(value, str):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be a string.")
            if len(value) < spec["minLength"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at least {spec['minLength']} character(s).",
                )
            if len(value) > spec["maxLength"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at most {spec['maxLength']} characters.",
                )
        else:  # integer
            if not isinstance(value, int) or isinstance(value, bool):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be an integer.")
            if value < spec["minimum"]:
                raise _ToolFailure(
                    "invalid_params", f"Parameter {key!r} must be >= {spec['minimum']}."
                )
            if value > spec["maximum"]:
                raise _ToolFailure(
                    "invalid_params", f"Parameter {key!r} must be <= {spec['maximum']}."
                )


def _segment_regex(segment: str) -> str:
    """Translate one glob segment: '*' and '?' stay within the segment."""
    out: list[str] = []
    for char in segment:
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
    return "".join(out)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a workspace glob ('*', '?', '**' segments) to an anchored regex.

    A non-final '**' segment matches zero or more whole path segments, so
    'a/**/b' also matches 'a/b'; a final '**' matches everything below.
    """
    segments = pattern.split("/")
    pieces: list[str] = []
    for index, segment in enumerate(segments):
        is_last = index == len(segments) - 1
        if segment == "**":
            pieces.append(".*" if is_last else r"(?:(?:[^/]+/)+)?")
            if not is_last:
                continue  # the group consumes its own separators
        else:
            pieces.append(_segment_regex(segment))
            if not is_last:
                pieces.append("/")
    return re.compile("^" + "".join(pieces) + "$")


def _clip_utf8(text: str, budget: int) -> tuple[str, int]:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes on a character boundary."""
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out), used


def _is_blocked_component(name: str) -> bool:
    """.git/ entries and .env / *.env names are never exposed to the model."""
    return name == ".git" or name == ".env" or fnmatch.fnmatchcase(name, "*.env")


class _LineReader:
    """Incremental UTF-8 line reader over a binary file handle.

    Lines split on ``\\n`` only, so numbering matches POSIX text files.
    Multi-byte characters split across read chunks are buffered by the
    incremental decoder; invalid sequences raise ``UnicodeDecodeError`` to
    the caller. ``bytes_read`` counts raw bytes pulled from the handle for
    scan budgets and ``has_more()`` cheaply reports whether content remains
    after a caller stops early.

    Bounds: a physical line longer than ``MAX_LINE_BYTES`` is delivered cut
    at the cap with ``truncated_line`` set and its remainder skipped in raw
    byte space; with ``max_bytes`` set, no chunk is read past that budget
    (one final read may probe for real end of file so a stream ending
    exactly at the budget is not reported as truncated), and
    ``truncated_line`` / ``has_more()`` tell the caller that content was
    left unread.
    """

    def __init__(self, handle: BinaryIO, *, max_bytes: int | None = None) -> None:
        self._handle = handle
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._pending = ""
        self._pending_bytes = 0
        self._eof = False
        self.bytes_read = 0
        self._max_bytes = max_bytes
        self._probed = False
        self._mid_line_cut = False
        self.truncated_line = False

    @property
    def _budget_exhausted(self) -> bool:
        return self._max_bytes is not None and self.bytes_read >= self._max_bytes

    def next_line(self) -> str | None:
        """The next line without its newline, or ``None`` when nothing remains.

        An oversized physical line is delivered cut (``truncated_line`` set)
        after its raw remainder was skipped. Once the byte budget is
        exhausted, at most one pending partial line is delivered and later
        calls return ``None``.
        """
        self.truncated_line = False
        while True:
            index = self._pending.find("\n")
            if index >= 0:
                line = self._pending[:index]
                self._pending = self._pending[index + 1 :]
                self._pending_bytes -= len(line.encode("utf-8")) + 1
                if line.endswith("\r"):
                    line = line[:-1]
                return line
            if self._eof:
                if not self._pending:
                    return None
                line = self._pending  # final line without a trailing newline
                self._pending = ""
                self._pending_bytes = 0
                return line
            if self._budget_exhausted:
                if self._mid_line_cut:
                    return None
                if not self._pending:
                    if not self._eof and not self._probed:
                        # One final read discovers real end of file so a
                        # stream ending exactly at the budget is not treated
                        # as truncated; it overshoots the budget by at most
                        # one chunk. Pending was empty, so the position is a
                        # line boundary and numbering stays correct.
                        self._probed = True
                        self._pull(force=True)
                        continue
                    return None
                # Budget hit inside a line. One probe may reveal that the
                # line actually ends here; otherwise the prefix is delivered
                # cut and the remainder of this physical line is never
                # reported.
                line = self._pending
                self._pending = ""
                self._pending_bytes = 0
                if not self._eof and not self._probed:
                    self._probed = True
                    self._pull(force=True)
                    if self._eof:
                        line += self._pending  # final flush may complete it
                        self._pending = ""
                        self._pending_bytes = 0
                        return line
                self._mid_line_cut = True
                return line
            if self._pending_bytes >= MAX_LINE_BYTES:
                # Oversized line: deliver the prefix cut at the cap, mark
                # the cut and skip the raw remainder of this physical line.
                self.truncated_line = True
                held, _used = _clip_utf8(self._pending, MAX_LINE_BYTES)
                self._pending = ""
                self._pending_bytes = 0
                self._skip_line_tail()
                return held
            self._pull()

    def has_more(self) -> bool:
        """Whether unread content remains; probes one more chunk if needed."""
        if self._pending:
            return True
        if self._eof:
            return False
        if self._budget_exhausted:
            if self._mid_line_cut:
                return True  # a cut line leaves its remainder unread
            if not self._probed:
                self._probed = True
                try:
                    self._pull(force=True)
                except UnicodeDecodeError:
                    return True  # an undecodable tail still counts as content
            return bool(self._pending) or not self._eof
        try:
            self._pull()
        except UnicodeDecodeError:
            return True  # an undecodable tail still counts as content
        return bool(self._pending) or not self._eof

    def _pull(self, *, force: bool = False) -> None:
        if not force and self._budget_exhausted:
            return
        chunk = self._handle.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            self._eof = True
            tail = self._decoder.decode(b"", final=True)
            self._pending += tail
            self._pending_bytes += len(tail.encode("utf-8"))
            return
        self.bytes_read += len(chunk)
        text = self._decoder.decode(chunk)
        self._pending += text
        self._pending_bytes += len(text.encode("utf-8"))

    def _skip_line_tail(self) -> None:
        """Discard the remainder of an oversized physical line in raw bytes.

        Reads raw chunks searching for the terminating newline without
        decoding or buffering the skipped bytes, honoring the byte budget.
        The decoder is replaced because its buffered partial bytes belong to
        the skipped tail; leftover bytes after the newline seed the next
        line.
        """
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        while not self._eof and not self._budget_exhausted:
            chunk = self._handle.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                self._eof = True
                return
            self.bytes_read += len(chunk)
            index = chunk.find(b"\n")
            if index >= 0:
                leftover = chunk[index + 1 :]
                self._pending = self._decoder.decode(leftover)
                self._pending_bytes = len(self._pending.encode("utf-8"))
                return
        if not self._eof:
            # The budget stopped the skip inside this line: its remainder is
            # unread and line numbering cannot resume past it.
            self._mid_line_cut = True


class WorkspaceTools:
    """The four workspace tools (Glob / Grep / Read / Write) for one agent round.

    Paths are workspace-relative and symlink-safe. Tool-level failures come
    back as ``{"ok": False, "error": {"code", "message"}}`` envelopes with
    codes ``unknown_tool``, ``invalid_params``, ``path_not_allowed``,
    ``sensitive_path``, ``not_found``, ``already_exists``,
    ``not_regular_file``, ``not_a_directory``, ``not_utf8``,
    ``content_too_large`` and ``io_error``; ``execute`` never raises for
    them. ``.git/``, ``.env`` / ``*.env`` entries and the configured
    sensitive key files are skipped by traversal and refused on direct
    access, including through symlinks that resolve to them.
    """

    def __init__(self, root: Path, sensitive_paths: Sequence[Path] = ()) -> None:
        if not root.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {root} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        self._root = root.resolve()
        self._sensitive_resolved: frozenset[Path] = frozenset(
            dict.fromkeys(Path(entry).resolve() for entry in sensitive_paths)
        )
        self._sensitive_rel: tuple[str, ...] = ()
        self._extend_sensitive_rel(self._sensitive_resolved)
        self._created: list[str] = []

    # ---- public API -----------------------------------------------------------

    @property
    def root(self) -> Path:
        """Resolved absolute path of the workspace directory."""
        return self._root

    def add_sensitive_paths(self, paths: Sequence[Path]) -> None:
        """Extend the protected set in place; already protected paths are kept.

        The chat TUI calls this when ``/connect`` saves a provider: before any
        key can be typed the config file is protected (the wizard writes
        inline ``api_key`` values into it), and after a save the new entries'
        key paths join the set, so the running session never exposes key
        material to the file tools. Only ever called while no turn runs, so
        no worker can observe the swap.
        """
        resolved: dict[Path, None] = dict.fromkeys(self._sensitive_resolved)
        for entry in paths:
            resolved.setdefault(Path(entry).resolve())
        self._sensitive_resolved = frozenset(resolved)
        self._extend_sensitive_rel(resolved)

    def _extend_sensitive_rel(self, resolved: Iterable[Path]) -> None:
        """Recompute the workspace-relative sensitive prefixes."""
        rels: set[str] = set(self._sensitive_rel)
        for target in resolved:
            with contextlib.suppress(ValueError):
                rel = target.relative_to(self._root)
                if rel.as_posix() != ".":
                    rels.add(rel.as_posix())
        self._sensitive_rel = tuple(sorted(rels))

    def schemas(self) -> list[dict]:
        """JSON Schema definitions of the four tools (fresh copies)."""
        return copy.deepcopy(_TOOL_SCHEMAS)

    def execute(self, name: str, params: dict) -> dict:
        """Validate and run one tool call; always returns a result envelope."""
        schema = _SCHEMA_BY_NAME.get(name) if isinstance(name, str) else None
        if schema is None:
            result = _error("unknown_tool", f"Unknown tool {name!r}.")
        else:
            try:
                data = self._dispatch(name, params)
                result = {"ok": True, "data": data}
            except _ToolFailure as failure:
                result = _error(failure.code, failure.message)
            except OSError:
                result = _error(
                    "io_error", f"Tool {name} failed with an operating-system error."
                )
        if result["ok"]:
            log_event("agent_tool", tool=name, ok=True)
        else:
            log_event("agent_tool", tool=name, ok=False, code=result["error"]["code"])
        return result

    def created_files(self) -> tuple[str, ...]:
        """Relative posix paths created by Write so far, in order, no duplicates."""
        return tuple(self._created)

    # ---- dispatch ---------------------------------------------------------------

    def _dispatch(self, name: str, params: dict) -> dict[str, Any]:
        _validate_params(_SCHEMA_BY_NAME[name], params)
        if name == "Glob":
            return self._glob(params["pattern"])
        if name == "Grep":
            return self._grep(params["query"], params["pattern"])
        if name == "Read":
            return self._read(params["path"], params.get("start_line"), params.get("line_count"))
        return self._write(params["path"], params["content"])

    # ---- shared path safety -----------------------------------------------------

    def _is_sensitive_rel(self, rel: str) -> bool:
        if rel in self._sensitive_rel:
            return True
        return any(rel.startswith(entry + "/") for entry in self._sensitive_rel)

    def _is_sensitive_resolved(self, resolved: Path) -> bool:
        return resolved in self._sensitive_resolved

    def _normalize_rel(self, raw: str, *, kind: str) -> str:
        """Normalize a model-supplied relative path/pattern; reject escapes."""
        if "\x00" in raw:
            raise _ToolFailure("path_not_allowed", f"{kind} must not contain null bytes.")
        if posixpath.isabs(raw):
            raise _ToolFailure(
                "path_not_allowed", f"{kind} must be workspace-relative, not absolute."
            )
        normalized = posixpath.normpath(raw)
        if normalized.startswith("/"):
            raise _ToolFailure("path_not_allowed", f"{kind} must be workspace-relative.")
        if ".." in normalized.split("/"):
            raise _ToolFailure(
                "path_not_allowed", f"{kind} must not escape the workspace with '..'."
            )
        return normalized

    def _direct_target(self, raw: str, *, final_must_exist: bool) -> tuple[Path, str]:
        """Validate a direct path argument; return (absolute target, rel posix).

        Walks components with ``lstat``: every symlink component must resolve
        back inside the workspace (else ``path_not_allowed``) and never onto
        a sensitive key file (``sensitive_path``). ``.git`` / ``*.env`` style
        components and configured sensitive paths are refused outright, even
        when they do not exist.
        """
        rel = self._normalize_rel(raw, kind="path")
        if rel == ".":
            return self._root, "."
        parts = rel.split("/")
        current = self._root
        walked: list[str] = []
        for index, part in enumerate(parts):
            walked.append(part)
            acc = "/".join(walked)
            if _is_blocked_component(part) or self._is_sensitive_rel(acc):
                raise _ToolFailure(
                    "sensitive_path",
                    f"Path {acc!r} is protected; file tools cannot access it.",
                )
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError as err:
                if index == len(parts) - 1 and not final_must_exist:
                    return current, rel  # a Write target may be new
                raise _ToolFailure(
                    "not_found", f"Path {rel!r} does not exist in the workspace."
                ) from err
            except NotADirectoryError as err:
                raise _ToolFailure(
                    "not_a_directory",
                    f"A parent component of {rel!r} is not a directory.",
                ) from err
            except OSError as err:
                raise _ToolFailure("io_error", f"Cannot inspect path {rel!r}.") from err
            if stat.S_ISLNK(st.st_mode):
                resolved = current.resolve()
                if self._is_sensitive_resolved(resolved):
                    raise _ToolFailure(
                        "sensitive_path", f"Path {rel!r} resolves to a protected key file."
                    )
                if not resolved.is_relative_to(self._root):
                    raise _ToolFailure(
                        "path_not_allowed",
                        f"Path {rel!r} escapes the workspace through a symlink.",
                    )
                current = resolved
        return current, rel

    # ---- traversal ---------------------------------------------------------------

    def _iter_files(self) -> Iterator[str]:
        """Yield workspace-relative posix paths of regular files.

        Directory symlinks are never followed and no symlink is listed;
        ``.git`` / ``*.env`` components and sensitive entries are pruned.
        """
        root_str = str(self._root)
        stack = [self._root]
        while stack:
            directory = stack.pop()
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                if _is_blocked_component(entry.name):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError:
                    continue
                rel = Path(os.path.relpath(entry.path, root_str)).as_posix()
                if self._is_sensitive_rel(rel):
                    continue
                if is_dir:
                    stack.append(entry.path)
                elif is_file:
                    yield rel

    # ---- Glob ----------------------------------------------------------------------

    def _glob(self, pattern: str) -> dict[str, Any]:
        rel = self._normalize_rel(pattern, kind="pattern")
        regex = _glob_to_regex(rel)
        paths = [candidate for candidate in self._iter_files() if regex.match(candidate)]
        paths.sort()
        truncated = len(paths) > MAX_GLOB_ENTRIES
        data: dict[str, Any] = {"paths": paths[:MAX_GLOB_ENTRIES], "truncated": truncated}
        if truncated:
            data["note"] = f"Result truncated to the first {MAX_GLOB_ENTRIES} matching paths."
        return data

    # ---- Grep ----------------------------------------------------------------------

    def _grep(self, query: str, pattern: str) -> dict[str, Any]:
        rel = self._normalize_rel(pattern, kind="pattern")
        if "*" not in rel and "?" not in rel:
            return self._grep_single_file(rel, query)
        regex = _glob_to_regex(rel)
        candidates = sorted(c for c in self._iter_files() if regex.match(c))
        matches: list[dict[str, Any]] = []
        reasons: list[str] = []
        total_bytes = 0
        for candidate in candidates:
            if len(matches) >= MAX_GREP_MATCHES:
                reasons.append(f"Stopped at the {MAX_GREP_MATCHES}-match limit.")
                break
            if total_bytes >= MAX_GREP_TOTAL_SCAN_BYTES:
                reasons.append(
                    f"Stopped scanning at the {MAX_GREP_TOTAL_SCAN_BYTES}-byte total limit."
                )
                break
            result = self._scan_file(
                self._root / candidate,
                candidate,
                query,
                MAX_GREP_TOTAL_SCAN_BYTES - total_bytes,
            )
            if result is None:
                continue  # unreadable or non-UTF-8 files are skipped
            scanned, file_matches, scan_truncated, line_cut = result
            total_bytes += scanned
            matches.extend(file_matches)
            if scan_truncated:
                reasons.append(
                    f"File {candidate!r} was truncated at the"
                    f" {MAX_GREP_SCAN_BYTES}-byte scan limit."
                )
            if line_cut:
                reasons.append(
                    f"File {candidate!r} had a line truncated at the"
                    f" {MAX_LINE_BYTES}-byte per-line limit."
                )
            if len(matches) > MAX_GREP_MATCHES:
                del matches[MAX_GREP_MATCHES:]
                reasons.append(f"Stopped at the {MAX_GREP_MATCHES}-match limit.")
                break
        data: dict[str, Any] = {"matches": matches, "truncated": bool(reasons)}
        if reasons:
            data["note"] = " ".join(reasons)
        return data

    def _grep_single_file(self, rel: str, query: str) -> dict[str, Any]:
        target, direct_rel = self._direct_target(rel, final_must_exist=True)
        try:
            st = os.stat(target)
        except FileNotFoundError as err:
            raise _ToolFailure(
                "not_found", f"Path {direct_rel!r} does not exist in the workspace."
            ) from err
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot inspect {direct_rel!r}.") from err
        if not stat.S_ISREG(st.st_mode):
            raise _ToolFailure("not_regular_file", f"Path {direct_rel!r} is not a regular file.")
        result = self._scan_file(target, direct_rel, query, MAX_GREP_TOTAL_SCAN_BYTES)
        if result is None:
            raise _ToolFailure("not_utf8", f"File {direct_rel!r} is not valid UTF-8 text.")
        _, file_matches, scan_truncated, line_cut = result
        reasons: list[str] = []
        truncated = scan_truncated or line_cut
        if scan_truncated:
            reasons.append(
                f"File was truncated at the {MAX_GREP_SCAN_BYTES}-byte scan limit."
            )
        if line_cut:
            reasons.append(
                f"A line was truncated at the {MAX_LINE_BYTES}-byte per-line limit."
            )
        if len(file_matches) > MAX_GREP_MATCHES:
            del file_matches[MAX_GREP_MATCHES:]
            truncated = True
            reasons.append(f"Stopped at the {MAX_GREP_MATCHES}-match limit.")
        data: dict[str, Any] = {"matches": file_matches, "truncated": truncated}
        if reasons:
            data["note"] = " ".join(reasons)
        return data

    def _scan_file(
        self, target: Path, rel: str, query: str, byte_budget: int
    ) -> tuple[int, list[dict[str, Any]], bool, bool] | None:
        """Scan one file for literal ``query`` occurrences.

        Returns ``(bytes_scanned, matches, scan_truncated, line_cut)`` or
        ``None`` when the file is unreadable or not valid UTF-8 (skipped by
        traversal). ``scan_truncated`` reports unread content past the byte
        budget; ``line_cut`` reports a physical line longer than
        ``MAX_LINE_BYTES`` delivered truncated.
        """
        limit = min(MAX_GREP_SCAN_BYTES, max(byte_budget, 0))
        if limit <= 0:
            return (0, [], True, False)
        try:
            handle = open(target, "rb")
        except OSError:
            return None
        reader = _LineReader(handle, max_bytes=limit)
        matches: list[dict[str, Any]] = []
        scan_truncated = False
        line_cut = False
        number = 0
        try:
            while True:
                if reader.bytes_read > limit:
                    scan_truncated = reader.has_more()
                    break
                text = reader.next_line()
                if text is None:
                    scan_truncated = reader.has_more()
                    break
                number += 1
                if reader.truncated_line:
                    line_cut = True
                if query in text:
                    display = text
                    if len(text) > MAX_MATCH_TEXT_CHARS:
                        display = text[:MAX_MATCH_TEXT_CHARS] + "…"
                    matches.append({"path": rel, "line": number, "text": display})
        except UnicodeDecodeError:
            return None
        finally:
            handle.close()
        return reader.bytes_read, matches, scan_truncated, line_cut

    # ---- Read ------------------------------------------------------------------------

    def _read(
        self, path: str, start_line: int | None, line_count: int | None
    ) -> dict[str, Any]:
        target, rel = self._direct_target(path, final_must_exist=True)
        try:
            st = os.stat(target)
        except FileNotFoundError as err:
            raise _ToolFailure(
                "not_found", f"Path {rel!r} does not exist in the workspace."
            ) from err
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot inspect {rel!r}.") from err
        if not stat.S_ISREG(st.st_mode):
            raise _ToolFailure("not_regular_file", f"Path {rel!r} is not a regular file.")
        window = line_count if line_count is not None else MAX_READ_LINES
        first = start_line if start_line is not None else 1
        lines: list[dict[str, Any]] = []
        collected = 0
        stop_reason: str | None = None
        line_cap_hit = False
        try:
            handle = open(target, "rb")
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot open {rel!r} for reading.") from err
        reader = _LineReader(handle, max_bytes=MAX_READ_SKIP_BYTES)
        try:
            number = 0
            text: str | None = None
            while True:
                current = reader.next_line()
                if current is None:
                    if reader.has_more():
                        stop_reason = "budget"
                    break  # start_line is beyond the end of the file
                number += 1
                if number >= first:
                    text = current
                    break
            while text is not None:
                if len(lines) >= window:
                    # ``text`` is the already-read line right after the
                    # returned window, so the file always continues here.
                    stop_reason = "window"
                    break
                if reader.truncated_line:
                    line_cap_hit = True
                encoded = len(text.encode("utf-8"))
                if collected + encoded > MAX_READ_BYTES:
                    remaining = MAX_READ_BYTES - collected
                    if remaining > 0:
                        clipped, used = _clip_utf8(text, remaining)
                        if clipped:
                            lines.append({"line": number, "text": clipped})
                            collected += used
                    stop_reason = "bytes"
                    break
                lines.append({"line": number, "text": text})
                collected += encoded
                nxt = reader.next_line()
                if nxt is None:
                    if reader.has_more():
                        stop_reason = "budget"
                    break
                number += 1
                text = nxt
        except UnicodeDecodeError as err:
            raise _ToolFailure("not_utf8", f"File {rel!r} is not valid UTF-8 text.") from err
        finally:
            handle.close()
        truncated = False
        note: str | None = None
        if stop_reason == "bytes":
            truncated = True
            note = f"Output truncated at the {MAX_READ_BYTES}-byte return limit."
        elif stop_reason == "window":
            truncated = True
            note = "File continues beyond the returned window."
        elif stop_reason == "budget":
            truncated = True
            note = (
                f"Stopped reading at the {MAX_READ_SKIP_BYTES}-byte per-call"
                " limit; the file may continue beyond it."
            )
        if line_cap_hit:
            truncated = True
            line_note = (
                f"A line longer than the {MAX_LINE_BYTES}-byte per-line limit"
                " was truncated."
            )
            note = line_note if note is None else f"{note} {line_note}"
        data: dict[str, Any] = {
            "path": rel,
            "start_line": first,
            "lines": lines,
            "truncated": truncated,
        }
        if note:
            data["note"] = note
        return data

    # ---- Write -------------------------------------------------------------------------

    def _write(self, path: str, content: str) -> dict[str, Any]:
        target, rel = self._direct_target(path, final_must_exist=False)
        payload = content.encode("utf-8")
        if len(payload) > MAX_WRITE_BYTES:
            raise _ToolFailure(
                "content_too_large",
                f"Content exceeds the {MAX_WRITE_BYTES}-byte write limit; nothing was written.",
            )
        try:
            os.lstat(target)
        except FileNotFoundError:
            pass
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot inspect {rel!r}.") from err
        else:
            raise _ToolFailure(
                "already_exists",
                f"Target {rel!r} already exists; Write creates new files only"
                " and keeps the original untouched.",
            )
        parent = target.parent
        try:
            parent_st = os.stat(parent)
        except FileNotFoundError as err:
            raise _ToolFailure(
                "not_found", f"Parent directory of {rel!r} does not exist."
            ) from err
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot inspect the parent of {rel!r}.") from err
        if not stat.S_ISDIR(parent_st.st_mode):
            raise _ToolFailure(
                "not_a_directory", f"Parent of {rel!r} is not a directory inside the workspace."
            )
        try:
            fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=".snow-write-")
        except OSError as err:
            raise _ToolFailure("io_error", f"Cannot stage a temporary file for {rel!r}.") from err
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except OSError as err:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise _ToolFailure(
                "io_error", f"Writing {rel!r} failed; nothing was left behind."
            ) from err
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        if rel not in self._created:
            self._created.append(rel)
        return {"path": rel, "bytes": len(payload)}
