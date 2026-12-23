"""Workspace file tools for the built-in agent loop.

Implements the six workspace tools the model may call during an agent
round - ``Glob``, ``Grep``, ``Read``, ``Write``, ``Edit`` and ``Bash`` - as
one ``WorkspaceTools`` instance bound to a single workspace root. The Edit
replacement engine lives in :mod:`~snow_agent.core.agent_edit`, the Bash
process runner in :mod:`~snow_agent.core.agent_shell` and the ignore rules
of file discovery in :mod:`~snow_agent.core.agent_ignore`; all reuse this
module's path-resolution boundary, atomic writer and result-envelope
contract, and their size caps are documented there. Paths follow ordinary
filesystem semantics: relative paths anchor at the workspace root, absolute
paths and ``..`` are honored as given, symlinks are followed on direct
access and traversal follows them with loop protection, and no path -
inside or outside the workspace, including ``.git/`` or ``.env`` style
entries and key files - is blocked on direct access. Glob and Grep discover
files the way ``git status`` does (ignore files honored, ``.git`` never
entered), and Glob additionally skips hidden entries unless asked. Results
report files inside the workspace as workspace-relative posix paths and
files outside it as normalized absolute posix paths.

Tool failures are returned to the model as ``{"ok": False, "error": ...}``
result objects and never raised - only contract violations outside a tool
call (an invalid workspace root) raise ``SnowError``. Logging records the
tool name and the ok flag or error code only, never parameters, query text,
command text or file contents.

Return-size caps are module constants; every capped result carries
``truncated: true`` plus a ``note`` naming the limit that hit:

- ``MAX_GLOB_ENTRIES`` paths per Glob (200) and ``MAX_GLOB_BYTES`` of text
  as the model receives it
- ``MAX_GREP_MATCHES`` matches or files per Grep (200) and
  ``MAX_GREP_OUTPUT_BYTES`` of text as the model receives it
- ``MAX_GREP_SCAN_BYTES`` scanned bytes per Grep file (512 KiB)
- ``MAX_GREP_TOTAL_SCAN_BYTES`` scanned bytes per Grep call (64 MiB)
- ``MAX_READ_LINES`` lines per Read (2000; also the schema max for ``limit``)
- ``MAX_READ_BYTES`` of text per Read page as the model receives it (a
  larger file continues at the line number the result names)
- ``MAX_READ_SKIP_BYTES`` raw bytes one Read call reads while skipping ahead
  to ``offset`` (8 MiB; deeper content returns a truncated marker instead of
  scanning the whole file)
- ``MAX_LINE_BYTES`` buffered bytes of one physical line (1 MiB; longer
  lines are delivered truncated with a marker and their remainder is
  skipped in raw byte space)
- ``MAX_WRITE_BYTES`` encoded content bytes per Write (256 KiB)
- ``MAX_MATCH_TEXT_CHARS`` characters kept per Grep match line (2000; cut
  text is marked with an ellipsis)
- Edit: ``MAX_EDIT_TEXT_BYTES`` / ``MAX_EDIT_FILE_BYTES`` in
  ``agent_edit``; Bash: ``MAX_BASH_*`` in ``agent_shell``

The listing caps measure the text the model receives, not the envelope it
is stored in: one line costs its number prefix, its text and a newline.
The envelope repeats structure on every line, which the model never sees,
so it is not what a page is measured by.
"""

from __future__ import annotations

import codecs
import contextlib
import copy
import difflib
import io
import os
import posixpath
import re
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from .agent_background import BackgroundCommandManager
from .agent_edit import apply_edit, build_diff_display
from .agent_ignore import glob_regex, iter_files
from .agent_images import (
    MAX_IMAGE_BYTES,
    PNG_SIGNATURE,
    ImagePart,
    is_png_bytes,
    png_image_part,
    validate_png_bytes,
)
from .agent_project_instructions import note_access
from .agent_shell import BashTool
from .agent_tool_cancel import tool_cancelled
from .agent_tool_params import canonical_arguments
from .agent_tool_results import TOOL_RESULT_PAGE_BYTES
from .agent_tool_schemas import (
    MAX_READ_LINES,
    MAX_WRITE_BYTES,
    SCHEMA_BY_NAME,
    ToolFailure,
    ignored_parameters_note,
    read_with_message_line,
    tool_error,
    validate_params,
)
from .errors import SnowError
from .logutil import log_event

#: Maximum number of paths returned by one Glob call.
MAX_GLOB_ENTRIES = 200
#: Maximum size of the paths one Glob returns, as the model receives them.
MAX_GLOB_BYTES = TOOL_RESULT_PAGE_BYTES
#: Maximum number of match objects returned by one Grep call.
MAX_GREP_MATCHES = 200
#: Maximum number of raw bytes scanned per file by Grep.
MAX_GREP_SCAN_BYTES = 512 * 1024
#: Maximum combined number of raw bytes scanned by one Grep call.
MAX_GREP_TOTAL_SCAN_BYTES = 64 * 1024 * 1024
#: Maximum size of the text one Read page holds as the model receives it; a
#: larger file continues at the line number the result names.
MAX_READ_BYTES = TOOL_RESULT_PAGE_BYTES
#: Maximum size of the text one Grep returns before it is cut short, as the
#: model receives it.
MAX_GREP_OUTPUT_BYTES = TOOL_RESULT_PAGE_BYTES
#: Maximum raw bytes one Read call reads from the file while skipping ahead
#: to ``offset``; content beyond the budget returns a truncated marker
#: instead of scanning the whole file.
MAX_READ_SKIP_BYTES = 8 * 1024 * 1024
#: Maximum buffered bytes of one physical line; longer lines are delivered
#: truncated (with a marker) and their remainder is skipped in raw byte
#: space instead of being buffered.
MAX_LINE_BYTES = 1024 * 1024
#: Maximum characters kept for one Grep match line; cut text gets an
#: ellipsis appended as its truncation marker.
MAX_MATCH_TEXT_CHARS = 2000

_STREAM_CHUNK_BYTES = 64 * 1024

HistoryLines = Callable[[Path, int], Iterator[str] | None]


@dataclass(frozen=True)
class FileChange:
    """A created or modified file, identified by its POSIX path.

    Turn results use workspace-relative paths. The direct Write/Edit
    ledger also accepts absolute paths for targets outside the workspace.
    """

    path: str
    change: str


def _line_bytes(number: int, text: str) -> int:
    """UTF-8 size of one Read line as the model receives it, newline included."""
    line = f"{number}: {text}\n"
    return len(line.encode("utf-8"))


def _clip_line(number: int, text: str, budget: int) -> tuple[str, int]:
    """The longest start of ``text`` whose line fits ``budget`` bytes."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if _line_bytes(number, text[:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    clipped = text[:low]
    return clipped, _line_bytes(number, clipped)


def _fit_list(items: list[str], most: int, budget: int) -> list[str]:
    """The first items of a listing that fit a count and a size as the model
    receives them, one path per line."""
    kept: list[str] = []
    used = 0
    for item in items:
        cost = _listing_bytes(item)
        if len(kept) >= most or used + cost > budget:
            break
        kept.append(item)
        used += cost
    return kept


def _listing_bytes(path: str) -> int:
    """UTF-8 size of one listed path as the model receives it, newline included."""
    return len(path.encode("utf-8")) + 1


def _match_bytes(number: int, text: str) -> int:
    """UTF-8 size of one Grep match as the model receives it, newline included."""
    line = f"  Line {number}: {text}\n"
    return len(line.encode("utf-8"))


def _names_hidden(pattern: str) -> bool:
    """Whether a glob pattern names a hidden entry, e.g. ``.github/**/*.yml``."""
    return any(
        segment.startswith(".") and segment not in (".", "..")
        for segment in pattern.split("/")
    )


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
        if tool_cancelled():
            raise ToolFailure("cancelled", "Reading stopped.")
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


class _Scan(NamedTuple):
    """What one Grep file scan found."""

    scanned: int  # raw bytes read
    found: list[tuple[int, str]]  # ``(line number, line text)`` pairs
    cut: bool  # content was left unread past the byte budget
    line_cut: bool  # a delivered line was shorter than in the file


class WorkspaceTools:
    """The six workspace tools (Glob / Grep / Read / Write / Edit / Bash).

    Paths follow ordinary filesystem semantics: workspace-relative by
    default, absolute paths and ``..`` honored, symlinks followed. Tool-level
    failures come back as ``{"ok": False, "error": {"code", "message"}}``
    envelopes with codes ``unknown_tool``, ``invalid_params``, ``not_found``,
    ``not_a_directory``, ``not_regular_file``, ``not_utf8``,
    ``invalid_regex``, ``old_string_not_found``, ``old_string_not_unique``,
    ``no_change``, ``content_too_large`` and ``io_error``; ``execute``
    never raises for them.
    """

    def __init__(
        self,
        root: Path,
        *,
        background: BackgroundCommandManager | None = None,
        read_guard: Callable[[Path], tuple[str, str] | None] | None = None,
        history_lines: HistoryLines | None = None,
    ) -> None:
        if not root.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {root} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        self._root = root.resolve()
        self._changes: list[FileChange] = []
        self._background = (
            background if background is not None else BackgroundCommandManager()
        )
        self._bash = BashTool(self._root, background=self._background)
        self._read_guard = read_guard
        self._history_lines = history_lines
        self._schemas = SCHEMA_BY_NAME
        if history_lines:
            self._schemas = {**SCHEMA_BY_NAME, "Read": read_with_message_line()}
        self._write_guard = None
        self._scope_note = None
        self._display = threading.local()
        self._images = threading.local()
        self._image_lock = threading.Lock()
        self._image_counter = 0

    def set_instruction_hooks(self, write_guard, scope_note) -> None:
        """Attach the session's project-instruction checks. ``None`` disables them."""
        self._write_guard = write_guard
        self._scope_note = scope_note

    def note_path(self, kind: str, path: Path) -> None:
        """Report a resolved path to the in-flight tool batch, if one is collecting."""
        note_access(kind, path)

    def refuse_write(self, target: Path) -> tuple[str, str] | None:
        """The instruction gate for one write, or ``None`` when the write may proceed."""
        guard = self._write_guard
        return guard(target) if guard is not None else None

    def annotate_scope(self, data: dict[str, Any], path: Path) -> dict[str, Any]:
        """Append an outside-project or unreadable-instruction note when one applies."""
        note = self._scope_note
        if note is None:
            return data
        extra = note(path)
        if extra:
            previous = data.get("note")
            data["note"] = f"{previous} {extra}" if previous else extra
        return data

    # ---- public API -----------------------------------------------------------

    @property
    def root(self) -> Path:
        """Resolved absolute path of the workspace directory."""
        return self._root

    @property
    def background(self) -> BackgroundCommandManager:
        """Background Bash command manager bound to this toolset."""
        return self._background

    def set_turn_token(self, token: object | None) -> None:
        """Tag foreground Bash calls with the running turn token."""
        self._bash.set_turn_token(token)

    def close(self) -> None:
        """Terminate every running background command owned by this toolset."""
        self._background.terminate_all()

    def schemas(self) -> list[dict]:
        """JSON Schema definitions of the six tools (fresh copies)."""
        return copy.deepcopy(list(self._schemas.values()))

    def execute(self, name: str, params: dict) -> dict:
        """Validate and run one tool call; always returns a result envelope."""
        self._set_last_display(None)
        self._set_last_images(())
        schema = SCHEMA_BY_NAME.get(name) if isinstance(name, str) else None
        if schema is None:
            result = tool_error(
                "unknown_tool",
                f"Unknown tool {name!r}. Available tools: {', '.join(SCHEMA_BY_NAME)}.",
            )
        else:
            try:
                result = self._dispatch(name, params)
            except ToolFailure as failure:
                result = tool_error(failure.code, failure.message)
            except OSError:
                result = tool_error(
                    "io_error", f"Tool {name} failed with an operating-system error."
                )
        if result["ok"]:
            log_event("agent_tool", tool=name, ok=True)
        else:
            log_event("agent_tool", tool=name, ok=False, code=result["error"]["code"])
        return result

    def changed_files(self) -> tuple[FileChange, ...]:
        """Files changed by Write / Edit so far, in first-change order, no duplicates."""
        return tuple(self._changes)

    def _set_last_display(self, display: dict[str, Any] | None) -> None:
        self._display.value = display

    def take_last_display(self) -> dict[str, Any] | None:
        """Pop the display-only metadata recorded by the latest Write / Edit."""
        return vars(self._display).pop("value", None)

    def _set_last_images(self, images: tuple[ImagePart, ...]) -> None:
        self._images.value = images

    def take_last_images(self) -> tuple[ImagePart, ...]:
        """Pop the multimodal image attachments recorded by the latest Read."""
        return vars(self._images).pop("value", ())

    def _next_image_number(self) -> int:
        with self._image_lock:
            self._image_counter += 1
            return self._image_counter

    def interrupt(self) -> None:
        """Terminate the running Bash command and its process group; idle no-op."""
        self._bash.interrupt()

    def record_change(self, rel: str, change: str) -> None:
        """Record the first change to ``rel``; later changes keep the original kind.

        The direct tool ledger preserves the first kind across a session.
        Turn results separately compare the workspace in TurnChanges.
        """
        if all(existing.path != rel for existing in self._changes):
            self._changes.append(FileChange(rel, change))

    # ---- dispatch ---------------------------------------------------------------

    def _dispatch(self, name: str, params: dict) -> dict[str, Any]:
        """Run one tool call and return its full result envelope.

        The arguments are first mapped onto the declared names and types
        (:mod:`~snow_agent.core.agent_tool_params`); the result's ``note``
        tells the model what that changed and which keys stayed unknown.
        """
        schema = self._schemas[name]
        if not isinstance(params, dict):
            raise ToolFailure("invalid_params", "Tool parameters must be a JSON object.")
        args, repairs = canonical_arguments(name, params)
        ignored = validate_params(schema, args)
        try:
            result = self._run(name, args)
        except ToolFailure as failure:
            result = tool_error(failure.code, failure.message)
        notes = list(repairs)
        ignored_note = ignored_parameters_note(schema, ignored)
        if ignored_note is not None:
            notes.append(ignored_note)
        if notes:
            result["note"] = " ".join(notes)
        return result

    def _run(self, name: str, args: dict) -> dict[str, Any]:
        if name == "Glob":
            return {
                "ok": True,
                "data": self._glob(
                    args["pattern"], args.get("path"), bool(args.get("hidden", False))
                ),
            }
        if name == "Grep":
            return {
                "ok": True,
                "data": self._grep(
                    args["pattern"],
                    args.get("path"),
                    args.get("glob"),
                    bool(args.get("ignore_case", False)),
                    args.get("output_mode") == "files_with_matches",
                    bool(args.get("literal", False)),
                ),
            }
        if name == "Read":
            return {
                "ok": True,
                "data": self._read(
                    args["file_path"], args.get("offset"), args.get("limit"),
                    args.get("message_line", 1) if self._history_lines else 1,
                ),
            }
        if name == "Write":
            return {"ok": True, "data": self._write(args["file_path"], args["content"])}
        if name == "Edit":
            return apply_edit(
                self,
                args["file_path"],
                args["old_string"],
                args["new_string"],
                bool(args.get("replace_all", False)),
            )
        return self._bash.execute(args)

    # ---- shared path resolution -------------------------------------------------

    def _display_path(self, target: Path) -> str:
        """Display form of an absolute target: workspace-relative inside the
        workspace root, normalized absolute posix outside it."""
        try:
            return target.relative_to(self._root).as_posix()
        except ValueError:
            return target.as_posix()

    def _direct_target(self, raw: str, base: Path | None = None) -> tuple[Path, str]:
        """Resolve a direct path argument; return (absolute target, display).

        Ordinary filesystem semantics: ``\x00`` is the only rejected byte
        (``invalid_params``), relative paths anchor at ``base`` when given
        (the directory a Glob / Grep ``path`` names) and at the workspace
        root otherwise, absolute paths and ``..`` are honored as given, and
        symlinks are followed by ``Path.resolve``.
        """
        if "\x00" in raw:
            raise ToolFailure("invalid_params", "path must not contain null bytes.")
        given = Path(raw)
        target = given if given.is_absolute() else (self._root if base is None else base) / given
        resolved = target.resolve()
        return resolved, self._display_path(resolved)

    def missing_file_message(self, target: Path, display: str) -> str:
        """``File not found`` for ``display``, plus similar names that exist."""
        message = f"File not found: {display!r}."
        close = self._similar_names(target)
        return f"{message} Did you mean: {', '.join(close)}?" if close else message

    def _similar_names(self, target: Path) -> list[str]:
        """Display paths of up to three existing files named like ``target``.

        The same name in another letter case counts first; otherwise the
        closest names in the file's directory and in the workspace root.
        """
        names: dict[str, Path] = {}
        for directory in dict.fromkeys((target.parent, self._root)):
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                if entry.name != target.name and entry.is_file():
                    names.setdefault(entry.name, Path(entry.path))
        wanted = target.name
        folded = [name for name in names if name.lower() == wanted.lower()]
        close = folded + [
            name
            for name in difflib.get_close_matches(wanted, list(names), n=3, cutoff=0.6)
            if name not in folded
        ]
        return [self._display_path(names[name]) for name in close[:3]]

    def _stat_regular(self, target: Path, display: str) -> os.stat_result:
        """``os.stat`` with the shared error classification for direct targets."""
        try:
            st = os.stat(target)
        except FileNotFoundError as err:
            raise ToolFailure("not_found", self.missing_file_message(target, display)) from err
        except NotADirectoryError as err:
            raise ToolFailure(
                "not_a_directory",
                f"A parent component of {display!r} is not a directory.",
            ) from err
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot inspect {display!r}.") from err
        if not stat.S_ISREG(st.st_mode):
            if stat.S_ISDIR(st.st_mode):
                raise ToolFailure(
                    "not_regular_file",
                    f"{display!r} is a directory, not a file; use Glob to list it.",
                )
            raise ToolFailure("not_regular_file", f"{display!r} is not a regular file.")
        return st

    def _stat_path(self, target: Path, display: str, what: str) -> os.stat_result:
        """``os.stat`` of a path argument, classified when it cannot be reached."""
        try:
            return os.stat(target)
        except FileNotFoundError as err:
            raise ToolFailure("not_found", f"{what} does not exist: {display!r}.") from err
        except NotADirectoryError as err:
            raise ToolFailure(
                "not_a_directory",
                f"A parent component of {display!r} is not a directory.",
            ) from err
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot inspect {display!r}.") from err

    def _search_directory(self, path: str | None) -> Path | None:
        """The directory a Glob ``path`` names; ``None`` keeps the workspace.

        A path that is missing or not a directory fails the call: an empty
        listing would not tell the two apart.
        """
        if path is None:
            self.note_path("search", self._root)
            return None
        target, display = self._direct_target(path)
        self.note_path("search", target)
        if not stat.S_ISDIR(self._stat_path(target, display, "Search path").st_mode):
            raise ToolFailure(
                "not_a_directory", f"Search path is not a directory: {display!r}."
            )
        return target

    # ---- Glob ----------------------------------------------------------------------

    def _glob_base(
        self, pattern: str, directory: Path | None = None
    ) -> tuple[Path, str]:
        """Split a glob pattern into (static traversal base, wildcard tail).

        The components before the first wildcard form the static base
        directory: a relative pattern anchors at ``directory`` when given
        and at the workspace root otherwise (``..`` escapes allowed), an
        absolute pattern at its own filesystem location.
        """
        if "\x00" in pattern:
            raise ToolFailure("invalid_params", "pattern must not contain null bytes.")
        segments = pattern.split("/")
        wildcard_index = next(
            (
                index
                for index, segment in enumerate(segments)
                if any(char in segment for char in "*?[")
            ),
            len(segments) - 1,
        )
        prefix = segments[:wildcard_index]
        tail = "/".join(segments[wildcard_index:])
        if posixpath.isabs(pattern):
            base = Path("/", *prefix).resolve()
        else:
            base = (self._root if directory is None else directory).joinpath(*prefix).resolve()
        return base, tail

    def _glob(
        self, pattern: str, path: str | None = None, hidden: bool = False
    ) -> dict[str, Any]:
        base, tail = self._glob_base(pattern, self._search_directory(path))
        matching: list[str] = []
        paths: list[str] = []
        note: str | None = None
        if base.is_dir():
            regex = glob_regex(tail)
            matching = sorted(
                self._display_path(candidate)
                for candidate, _parts in iter_files(
                    base, self._root, hidden=hidden or _names_hidden(pattern)
                )
                if regex.fullmatch(candidate.relative_to(base).as_posix())
            )
            paths = _fit_list(matching, MAX_GLOB_ENTRIES, MAX_GLOB_BYTES)
        else:
            # The pattern names a directory of its own: say so instead of
            # returning a listing that merely looks empty.
            shown = self._display_path(base)
            note = (
                f"{shown!r} is not a directory."
                if base.exists()
                else f"Directory {shown!r} does not exist."
            )
        truncated = len(matching) > len(paths)
        data: dict[str, Any] = {"paths": paths, "truncated": truncated}
        if truncated:
            cut = f"Result truncated to the first {len(paths)} matching paths."
            note = cut if note is None else f"{note} {cut}"
        if note is not None:
            data["note"] = note
        directory = self._root if path is None else self._direct_target(path)[0]
        return self.annotate_scope(data, directory)

    # ---- Grep ----------------------------------------------------------------------

    def _matcher(self, pattern: str, *, literal: bool, ignore_case: bool) -> re.Pattern[str]:
        """The per-line regular expression for one Grep call."""
        try:
            return re.compile(
                re.escape(pattern) if literal else pattern,
                re.IGNORECASE if ignore_case else 0,
            )
        except re.error as err:
            raise ToolFailure(
                "invalid_regex",
                f"Invalid regular expression {pattern!r}: {err}. Fix the"
                " pattern, or set literal=true to search for exact text.",
            ) from err

    def _grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        ignore_case: bool = False,
        files_only: bool = False,
        literal: bool = False,
    ) -> dict[str, Any]:
        regex = self._matcher(pattern, literal=literal, ignore_case=ignore_case)
        if glob is not None and "\x00" in glob:
            raise ToolFailure("invalid_params", "glob must not contain null bytes.")
        candidates: list[tuple[Path, str]]
        single: tuple[Path, str] | None = None
        base = noted = self._root
        if path is None:
            self.note_path("search", self._root)
        else:
            target, display = self._direct_target(path)
            noted = target
            self.note_path("search", target)
            if stat.S_ISDIR(self._stat_path(target, display, "Search path").st_mode):
                base = target
            else:
                # One file named outright is searched alone.
                self._stat_regular(target, display)
                single = (target, display)
        if single is not None:
            candidates = [single]
        else:
            # Like gitignore, a filter without a slash matches at any depth.
            glob_re = None if glob is None else glob_regex(glob if "/" in glob else f"**/{glob}")
            candidates = [
                (candidate, self._display_path(candidate))
                for candidate, _parts in iter_files(base, self._root, hidden=True)
                if glob_re is None
                or glob_re.fullmatch(candidate.relative_to(base).as_posix())
            ]
        candidates.sort(key=lambda item: item[1])
        matches: list[dict[str, Any]] = []
        files: list[str] = []
        notes: list[str] = []
        total_bytes = 0
        size = 0
        reason: str | None = None
        for candidate, display in candidates:
            if tool_cancelled():
                raise ToolFailure("cancelled", "Search stopped.")
            kept = files if files_only else matches
            if len(kept) >= MAX_GREP_MATCHES:
                what = "file" if files_only else "match"
                reason = f"Stopped at the {MAX_GREP_MATCHES}-{what} limit."
            elif size >= MAX_GREP_OUTPUT_BYTES:
                reason = "Stopped at the output size limit."
            elif total_bytes >= MAX_GREP_TOTAL_SCAN_BYTES:
                reason = (
                    f"Stopped scanning at the {MAX_GREP_TOTAL_SCAN_BYTES}-byte total limit."
                )
            if reason is not None:
                break
            scan = self._scan_file(
                candidate,
                regex,
                MAX_GREP_TOTAL_SCAN_BYTES - total_bytes,
                first_only=files_only,
            )
            if scan is None:
                if single is not None:
                    raise ToolFailure(
                        "not_utf8", f"File {display!r} is not valid UTF-8 text."
                    )
                continue  # unreadable or non-UTF-8 files are skipped
            total_bytes += scan.scanned
            if scan.cut:
                notes.append(f"File {display!r} was not fully scanned.")
            if scan.line_cut:
                notes.append(
                    f"A matching line in {display!r} exceeded the"
                    f" {MAX_LINE_BYTES}-byte per-line limit and was cut."
                )
            if files_only:
                if not scan.found:
                    continue
                cost = _listing_bytes(display)
                if size + cost > MAX_GREP_OUTPUT_BYTES:
                    reason = "Stopped at the output size limit."
                    break
                files.append(display)
                size += cost
                continue
            for number, text in scan.found:
                cost = _match_bytes(number, text)
                if not matches or matches[-1]["path"] != display:
                    # The text names the file above its first match on the page.
                    cost += _listing_bytes(display)
                if len(matches) >= MAX_GREP_MATCHES:
                    reason = f"Stopped at the {MAX_GREP_MATCHES}-match limit."
                elif size + cost > MAX_GREP_OUTPUT_BYTES:
                    reason = "Stopped at the output size limit."
                if reason is not None:
                    break
                matches.append({"path": display, "line": number, "text": text})
                size += cost
            if reason is not None:
                break
        if reason is not None:
            notes.append(reason)
        data: dict[str, Any] = {
            "matches": matches,
            "files": files,
            "truncated": bool(notes),
        }
        if notes:
            data["note"] = " ".join(notes)
        return self.annotate_scope(data, noted)

    def _history_page(
        self, target: Path, budget: int, message_line: int = 1, first: int = 1
    ) -> io.BytesIO | None:
        """Both Read and Grep must see the same projection, including directory scans."""
        if self._history_lines is None:
            return None
        lines = self._history_lines(target, message_line)
        if lines is None:
            return None
        page = io.BytesIO()
        for line in islice(lines, first - 1, None):
            page.write((line + "\n").encode("utf-8"))
            if page.tell() > budget:  # Include a lookahead line for pagination.
                break
        page.seek(0)
        return page

    def _scan_file(
        self,
        target: Path,
        regex: re.Pattern[str],
        byte_budget: int,
        *,
        first_only: bool = False,
    ) -> _Scan | None:
        """Scan one file for lines matching ``regex``, or ``None`` when the
        file is unreadable or not valid UTF-8. With ``first_only`` the scan
        stops at the first match."""
        limit = min(MAX_GREP_SCAN_BYTES, max(byte_budget, 0))
        if limit <= 0:
            return _Scan(0, [], True, False)
        try:
            page = self._history_page(target, limit)
            handle = page if page is not None else open(target, "rb")
        except OSError:
            return None
        reader = _LineReader(handle, max_bytes=limit)
        found: list[tuple[int, str]] = []
        cut = False
        line_cut = False
        number = 0
        try:
            while True:
                if reader.bytes_read > limit:
                    cut = reader.has_more()
                    break
                text = reader.next_line()
                if text is None:
                    cut = reader.has_more()
                    break
                number += 1
                if regex.search(text):
                    shown = text
                    if len(text) > MAX_MATCH_TEXT_CHARS or reader.truncated_line:
                        shown = text[:MAX_MATCH_TEXT_CHARS] + "…"
                        line_cut = line_cut or reader.truncated_line
                    found.append((number, shown))
                    if first_only:
                        break
        except UnicodeDecodeError:
            return None
        finally:
            handle.close()
        return _Scan(reader.bytes_read, found, cut, line_cut)

    # ---- Read ------------------------------------------------------------------------

    def _read(
        self, file_path: str, offset: int | None, limit: int | None, message_line: int = 1
    ) -> dict[str, Any]:
        target, rel = self._direct_target(file_path)
        self.note_path("read", target)
        st = self._stat_regular(target, rel)
        if self._read_guard is not None:
            blocked = self._read_guard(target)
            if blocked is not None:
                raise ToolFailure(blocked[0], blocked[1])
        window = limit if limit is not None else MAX_READ_LINES
        first = offset if offset is not None else 1
        lines: list[dict[str, Any]] = []
        collected = 0
        stop: str | None = None
        line_cap_hit = False
        try:
            page = self._history_page(target, MAX_READ_BYTES, message_line, first)
            if page is None and target.suffix.lower() == ".png":
                return self._read_png(target, rel, st, offset=offset, limit=limit)
            handle = page if page is not None else open(target, "rb")
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot open {rel!r} for reading.") from err
        if page is None:
            try:
                head = handle.read(len(PNG_SIGNATURE))
                if is_png_bytes(head):
                    handle.close()
                    return self._read_png(target, rel, st, offset=offset, limit=limit)
                handle.seek(0)
            except OSError as err:
                handle.close()
                raise ToolFailure("io_error", f"Cannot open {rel!r} for reading.") from err
        reader = _LineReader(handle, max_bytes=MAX_READ_SKIP_BYTES)
        try:
            number = first - 1 if page is not None else 0
            text: str | None = None
            while True:
                current = reader.next_line()
                if current is None:
                    if reader.has_more():
                        stop = "budget"
                    break  # offset is beyond the end of the file
                number += 1
                if number >= first:
                    text = current
                    break
            while text is not None:
                if reader.truncated_line:
                    line_cap_hit = True
                if len(lines) >= window:
                    # ``text`` is the already-read line right after the
                    # returned window, so the file always continues here.
                    stop = "window"
                    break
                cost = _line_bytes(number, text)
                if collected + cost > MAX_READ_BYTES and lines:
                    stop = "bytes"
                    break
                keep = text
                if cost > MAX_READ_BYTES:
                    # One line alone exceeds a page: return its start.
                    keep, cost = _clip_line(number, text, MAX_READ_BYTES)
                    stop = "oversized"
                lines.append({"line": number, "text": keep})
                collected += cost
                if stop is not None:
                    break
                nxt = reader.next_line()
                if nxt is None:
                    if reader.has_more():
                        stop = "budget"
                    break
                number += 1
                text = nxt
        except UnicodeDecodeError as err:
            raise ToolFailure("not_utf8", f"File {rel!r} is not valid UTF-8 text.") from err
        finally:
            handle.close()
        truncated = False
        note: str | None = None
        next_offset: int | None = None
        total: int | None = None
        if stop == "window" or stop == "bytes":
            # ``number`` is the first line the page left out.
            truncated = True
            next_offset = number
            note = "File continues beyond the returned window."
        elif stop == "oversized":
            truncated = True
            next_offset = number + 1  # the rest of the cut line is skipped
            note = "A line longer than a page was cut; the rest of it is skipped."
        elif stop == "budget":
            truncated = True
            note = (
                f"Stopped reading at the {MAX_READ_SKIP_BYTES}-byte per-call"
                " limit; the file may continue beyond it."
            )
        elif not lines and first > 1:
            note = f"Offset {first} is past the end of the file ({number} lines)."
        else:
            total = number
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
        if total is not None:
            data["total_lines"] = total
        if next_offset is not None:
            data["next"] = next_offset
        if note:
            data["note"] = note
        return self.annotate_scope(data, target)

    def _read_png(
        self,
        target: Path,
        rel: str,
        st: os.stat_result,
        *,
        offset: int | None,
        limit: int | None,
    ) -> dict[str, Any]:
        if tool_cancelled():
            raise ToolFailure("cancelled", "Reading stopped.")
        if st.st_size > MAX_IMAGE_BYTES:
            raise ToolFailure(
                "image_too_large",
                f"Image {rel!r} is {st.st_size} bytes, exceeding the"
                f" {MAX_IMAGE_BYTES}-byte (5 MiB) limit.",
            )
        try:
            with open(target, "rb") as handle:
                raw = handle.read(MAX_IMAGE_BYTES + 1)
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot open {rel!r} for reading.") from err
        if tool_cancelled():
            raise ToolFailure("cancelled", "Reading stopped.")
        if len(raw) > MAX_IMAGE_BYTES:
            raise ToolFailure(
                "image_too_large",
                f"Image {rel!r} exceeds the {MAX_IMAGE_BYTES}-byte (5 MiB) limit.",
            )
        try:
            validate_png_bytes(raw)
        except ValueError as err:
            raise ToolFailure(
                "invalid_image",
                f"File {rel!r} is not a valid PNG image: {err}",
            ) from err
        image = png_image_part(self._next_image_number(), raw)
        self._set_last_images((image,))
        data: dict[str, Any] = {
            "path": rel,
            "media_type": image.media_type,
            "width": image.width,
            "height": image.height,
            "bytes": image.size_bytes,
            "image": image.label,
        }
        if offset is not None or limit is not None:
            data["note"] = "Line offset/limit do not apply to PNG images."
        return self.annotate_scope(data, target)

    # ---- Write -------------------------------------------------------------------------

    def _write(self, path: str, content: str) -> dict[str, Any]:
        target, rel = self._direct_target(path)
        self.note_path("write", target)
        blocked = self.refuse_write(target)
        if blocked:
            raise ToolFailure(blocked[0], blocked[1])
        payload = content.encode("utf-8")
        if len(payload) > MAX_WRITE_BYTES:
            raise ToolFailure(
                "content_too_large",
                f"Content exceeds the {MAX_WRITE_BYTES}-byte write limit; nothing was written.",
            )
        try:
            st = os.stat(target)
        except FileNotFoundError:
            st = None
        except NotADirectoryError as err:
            raise ToolFailure(
                "not_a_directory",
                f"A parent component of {rel!r} is not a directory.",
            ) from err
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot inspect {rel!r}.") from err
        mode: int | None = None
        parent_created = False
        previous_text: str | None = None
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                raise ToolFailure(
                    "not_regular_file",
                    f"Target {rel!r} is not a regular file; Write creates or"
                    " replaces regular files only.",
                )
            mode = stat.S_IMODE(st.st_mode)
            if st.st_size <= MAX_WRITE_BYTES:
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    previous_text = target.read_bytes().decode("utf-8")
        else:
            parent_created = not target.parent.exists()
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except NotADirectoryError as err:
                raise ToolFailure(
                    "not_a_directory",
                    f"A parent component of {rel!r} is not a directory.",
                ) from err
            except OSError as err:
                raise ToolFailure(
                    "io_error", f"Cannot create the parent directory of {rel!r}."
                ) from err
        self._atomic_write(target, rel, payload, mode)
        change = "modified" if mode is not None else "created"
        self.record_change(rel, change)
        self._set_last_display(
            build_diff_display(
                path=rel,
                change=change,
                old_text=previous_text if change == "modified" else None,
                new_text=content,
            )
        )
        data: dict[str, Any] = {"path": rel, "bytes": len(payload), "change": change}
        if previous_text == content:
            data["unchanged"] = True
        if parent_created:
            data["parent_created"] = True
        return data

    def _atomic_write(self, target: Path, rel: str, payload: bytes, mode: int | None) -> None:
        """Replace ``target`` atomically; a ``mode`` preserves permission bits.

        Writes into a sibling temporary file, fsyncs, restores the given
        permission bits and swaps it in with ``os.replace``; on failure the
        temporary file is removed and the target stays untouched.
        """
        try:
            fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".snow-write-")
        except OSError as err:
            raise ToolFailure("io_error", f"Cannot stage a temporary file for {rel!r}.") from err
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                if mode is not None:
                    os.fchmod(handle.fileno(), mode)
            os.replace(tmp_path, target)
        except OSError as err:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise ToolFailure(
                "io_error", f"Writing {rel!r} failed; nothing was left behind."
            ) from err
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
