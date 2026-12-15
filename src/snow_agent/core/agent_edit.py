"""Edit tool for the built-in agent loop: exact replace of a unique string.

Implements the ``Edit`` workspace tool engine behind :func:`apply_edit`,
which :class:`~snow_agent.core.agent_tools.WorkspaceTools` calls after
argument normalisation and schema validation. The workspace facade supplies
the shared path-resolution boundary (``_direct_target``: ordinary filesystem
semantics with symlink following and the inside/outside display rule), the
atomic writer (``_atomic_write``) and the change ledger (``record_change``),
so Edit follows exactly the same rules as Read and Write.

Contract: ``old_string`` must occur exactly once in the target file unless
``replace_all`` is set, in which case every occurrence is replaced. Zero
occurrences (``old_string_not_found``) and several occurrences without
``replace_all`` (``old_string_not_unique``) fail with the match count in the
message and leave the file byte-for-byte unchanged - nothing is written
before the match is validated; ``old_string`` equal to ``new_string`` is
refused as ``no_change``. On success the new content replaces the file
atomically (temp file + ``os.replace``) with the original permission bits
preserved, and the change is recorded as ``modified``.

Caps (module constants):

- ``MAX_EDIT_TEXT_BYTES`` encoded bytes accepted per ``old_string`` /
  ``new_string`` (256 KiB)
- ``MAX_EDIT_FILE_BYTES`` size of a file Edit may load and rewrite (8 MiB)
"""

from __future__ import annotations

from difflib import SequenceMatcher
import os
import stat
from typing import Any


#: Maximum diff lines stored in one display-only diff payload.
MAX_DISPLAY_DIFF_LINES = 120


def build_diff_display(
    *,
    path: str,
    change: str,
    old_text: str | None,
    new_text: str,
    context_lines: int = 2,
    max_lines: int = MAX_DISPLAY_DIFF_LINES,
    old_line_offset: int = 1,
    new_line_offset: int = 1,
) -> dict[str, Any]:
    """Compute a bounded, line-numbered display diff for Edit / Write.

    Pure display metadata carried on ``ToolCallFinished.display``; never
    enters the model-facing tool result envelope or session history.
    """
    if old_text is None:
        new_lines = new_text.splitlines()
        kept = [
            ("add", None, new_line_offset + idx, line)
            for idx, line in enumerate(new_lines[:max_lines])
        ]
        omitted = max(0, len(new_lines) - len(kept))
        hunks = (
            [
                {
                    "old_start": 0,
                    "old_count": 0,
                    "new_start": new_line_offset,
                    "new_count": len(new_lines),
                    "lines": kept,
                }
            ]
            if kept
            else []
        )
        return {
            "kind": "diff",
            "path": path,
            "change": change,
            "added": len(new_lines),
            "removed": 0,
            "hunks": hunks,
            "omitted_lines": omitted,
        }

    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    added = 0
    removed = 0
    hunks: list[dict[str, Any]] = []
    kept_total = 0
    omitted = 0

    for group in matcher.get_grouped_opcodes(n=context_lines):
        first, last = group[0], group[-1]
        hunk_lines: list[tuple[str, int | None, int | None, str]] = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for offset in range(i2 - i1):
                    if kept_total < max_lines:
                        hunk_lines.append(
                            (
                                "ctx",
                                old_line_offset + i1 + offset,
                                new_line_offset + j1 + offset,
                                old_lines[i1 + offset],
                            )
                        )
                        kept_total += 1
                    else:
                        omitted += 1
            elif tag == "delete":
                removed += i2 - i1
                for i in range(i1, i2):
                    if kept_total < max_lines:
                        hunk_lines.append(("del", old_line_offset + i, None, old_lines[i]))
                        kept_total += 1
                    else:
                        omitted += 1
            elif tag == "insert":
                added += j2 - j1
                for j in range(j1, j2):
                    if kept_total < max_lines:
                        hunk_lines.append(("add", None, new_line_offset + j, new_lines[j]))
                        kept_total += 1
                    else:
                        omitted += 1
            elif tag == "replace":
                removed += i2 - i1
                added += j2 - j1
                for i in range(i1, i2):
                    if kept_total < max_lines:
                        hunk_lines.append(("del", old_line_offset + i, None, old_lines[i]))
                        kept_total += 1
                    else:
                        omitted += 1
                for j in range(j1, j2):
                    if kept_total < max_lines:
                        hunk_lines.append(("add", None, new_line_offset + j, new_lines[j]))
                        kept_total += 1
                    else:
                        omitted += 1
        if hunk_lines:
            hunks.append(
                {
                    "old_start": old_line_offset + first[1],
                    "old_count": last[2] - first[1],
                    "new_start": new_line_offset + first[3],
                    "new_count": last[4] - first[3],
                    "lines": hunk_lines,
                }
            )

    return {
        "kind": "diff",
        "path": path,
        "change": change,
        "added": added,
        "removed": removed,
        "hunks": hunks,
        "omitted_lines": omitted,
    }


def build_edit_diff_display(
    *,
    path: str,
    original: str,
    old_text: str,
    new_text: str,
    context_lines: int = 2,
    max_lines: int = MAX_DISPLAY_DIFF_LINES,
) -> dict[str, Any]:
    """Slice the affected line window of an Edit and compute its line-numbered diff."""
    pos = original.index(old_text)
    end = pos + len(old_text)
    line_start = original.rfind("\n", 0, pos) + 1
    win_start = line_start
    for _ in range(context_lines):
        if win_start <= 0:
            break
        prev_nl = original.rfind("\n", 0, win_start - 1)
        win_start = 0 if prev_nl < 0 else prev_nl + 1
    if old_text.endswith("\n") and end > pos:
        line_end = end
    else:
        nl = original.find("\n", end)
        line_end = len(original) if nl < 0 else nl + 1
    win_end = line_end
    for _ in range(context_lines):
        if win_end >= len(original):
            break
        nxt_nl = original.find("\n", win_end)
        win_end = len(original) if nxt_nl < 0 else nxt_nl + 1
    base_line = original.count("\n", 0, win_start) + 1
    old_window = original[win_start:win_end]
    rel_pos = pos - win_start
    new_window = old_window[:rel_pos] + new_text + old_window[rel_pos + len(old_text) :]
    return build_diff_display(
        path=path,
        change="modified",
        old_text=old_window,
        new_text=new_window,
        context_lines=context_lines,
        max_lines=max_lines,
        old_line_offset=base_line,
        new_line_offset=base_line,
    )


class _EditFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


#: Maximum encoded bytes accepted for one ``old_string`` or ``new_string``.
MAX_EDIT_TEXT_BYTES = 256 * 1024
#: Maximum file size Edit loads and rewrites; larger files must be split.
MAX_EDIT_FILE_BYTES = 8 * 1024 * 1024


def apply_edit(
    workspace: Any,
    file_path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
) -> dict[str, Any]:
    """Run one Edit call against ``workspace``; returns the result envelope.

    ``workspace`` is the :class:`~snow_agent.core.agent_tools.WorkspaceTools`
    instance; it is typed loosely to keep the import graph acyclic.
    """
    try:
        return {
            "ok": True,
            "data": _edit(workspace, file_path, old_string, new_string, replace_all),
        }
    except _EditFailure as failure:
        return {
            "ok": False,
            "error": {"code": failure.code, "message": failure.message},
        }
    except OSError:
        return {
            "ok": False,
            "error": {
                "code": "io_error",
                "message": "Tool Edit failed with an operating-system error.",
            },
        }


def _edit(
    workspace: Any, file_path: str, old_string: str, new_string: str, replace_all: bool
) -> dict[str, Any]:
    target, rel = workspace._direct_target(file_path)
    note = getattr(workspace, "note_path", None)
    if callable(note):
        note("edit", target)
    refuse = getattr(workspace, "refuse_write", None)
    if callable(refuse):
        blocked = refuse(target)
        if blocked:
            raise _EditFailure(blocked[0], blocked[1])
    try:
        st = os.stat(target)
    except FileNotFoundError as err:
        missing = getattr(workspace, "missing_file_message", None)
        message = (
            missing(target, rel) if callable(missing) else f"File not found: {rel!r}."
        )
        raise _EditFailure("not_found", message) from err
    except NotADirectoryError as err:
        raise _EditFailure(
            "not_a_directory", f"A parent component of {rel!r} is not a directory."
        ) from err
    except OSError as err:
        raise _EditFailure("io_error", f"Cannot inspect {rel!r}.") from err
    if stat.S_ISDIR(st.st_mode):
        raise _EditFailure(
            "not_regular_file", f"{rel!r} is a directory, not a file; use Glob to list it."
        )
    if not stat.S_ISREG(st.st_mode):
        raise _EditFailure("not_regular_file", f"{rel!r} is not a regular file.")
    if st.st_size > MAX_EDIT_FILE_BYTES:
        raise _EditFailure(
            "content_too_large",
            f"File {rel!r} exceeds the {MAX_EDIT_FILE_BYTES}-byte edit limit;"
            " edit it in smaller pieces via Write.",
        )
    for name, text in (("old_string", old_string), ("new_string", new_string)):
        if len(text.encode("utf-8")) > MAX_EDIT_TEXT_BYTES:
            raise _EditFailure(
                "content_too_large",
                f"{name} exceeds the {MAX_EDIT_TEXT_BYTES}-byte limit.",
            )
    try:
        original = target.read_bytes().decode("utf-8")
    except UnicodeDecodeError as err:
        raise _EditFailure("not_utf8", f"File {rel!r} is not valid UTF-8 text.") from err
    except OSError as err:
        raise _EditFailure("io_error", f"Cannot read {rel!r}.") from err
    count = original.count(old_string)
    if count == 0:
        message = (
            "old_string was not found in the file (0 matches); the file is"
            " unchanged. Read the file and copy the exact text verbatim,"
            " including whitespace and indentation, together with enough"
            " surrounding lines to anchor the edit."
        )
        if "\r\n" in original:
            message += (
                " This file uses CRLF line endings: Read hides the trailing"
                " \r of each line, so a multi-line old_string must contain"
                " the \r\n breaks, or edit text within a single line."
            )
        raise _EditFailure("old_string_not_found", message)
    if count > 1 and not replace_all:
        raise _EditFailure(
            "old_string_not_unique",
            f"old_string appears {count} times in the file; the file is"
            " unchanged. Extend old_string with surrounding lines so exactly"
            " one occurrence matches, or set replace_all=true to replace"
            " every occurrence.",
        )
    if old_string == new_string:
        raise _EditFailure(
            "no_change",
            "old_string and new_string are identical; the file is unchanged.",
        )
    updated = (
        original.replace(old_string, new_string)
        if replace_all
        else original.replace(old_string, new_string, 1)
    )
    payload = updated.encode("utf-8")
    workspace._atomic_write(target, rel, payload, stat.S_IMODE(st.st_mode))
    workspace.record_change(rel, "modified")
    setter = getattr(workspace, "_set_last_display", None)
    if callable(setter):
        setter(
            build_edit_diff_display(
                path=rel, original=original, old_text=old_string, new_text=new_string
            )
        )
    return {
        "path": rel,
        "bytes": len(payload),
        "change": "modified",
        "replacements": count if replace_all else 1,
    }
