"""Edit tool for the built-in agent loop: single-occurrence exact replace.

Implements the ``Edit`` workspace tool engine behind :func:`apply_edit`,
which :class:`~snow_agent.core.agent_tools.WorkspaceTools` calls after
schema validation. The workspace facade supplies the shared path-resolution
boundary (``_direct_target``: ordinary filesystem semantics with symlink
following and the inside/outside display rule), the atomic writer
(``_atomic_write``) and the change ledger (``record_change``), so Edit
follows exactly the same rules as Read and Write.

Contract: ``old_text`` must occur exactly once in the target file. Zero
occurrences (``old_text_not_found``) and several occurrences
(``old_text_not_unique``) fail with the match count in the message and
leave the file byte-for-byte unchanged - nothing is written before the
match is validated. On success the new content replaces the file atomically
(temp file + ``os.replace``) with the original permission bits preserved,
and the change is recorded as ``modified``.

Caps (module constants):

- ``MAX_EDIT_TEXT_BYTES`` encoded bytes accepted per ``old_text`` /
  ``new_text`` (256 KiB)
- ``MAX_EDIT_FILE_BYTES`` size of a file Edit may load and rewrite (8 MiB)
"""

from __future__ import annotations

import os
import stat
from typing import Any


class _EditFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


#: Maximum encoded bytes accepted for one ``old_text`` or ``new_text``.
MAX_EDIT_TEXT_BYTES = 256 * 1024
#: Maximum file size Edit loads and rewrites; larger files must be split.
MAX_EDIT_FILE_BYTES = 8 * 1024 * 1024


def apply_edit(workspace: Any, path: str, old_text: str, new_text: str) -> dict[str, Any]:
    """Run one Edit call against ``workspace``; returns the result envelope.

    ``workspace`` is the :class:`~snow_agent.core.agent_tools.WorkspaceTools`
    instance; it is typed loosely to keep the import graph acyclic.
    """
    try:
        return {"ok": True, "data": _edit(workspace, path, old_text, new_text)}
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


def _edit(workspace: Any, path: str, old_text: str, new_text: str) -> dict[str, Any]:
    target, rel = workspace._direct_target(path)
    try:
        st = os.stat(target)
    except FileNotFoundError as err:
        raise _EditFailure("not_found", f"Path {rel!r} does not exist.") from err
    except NotADirectoryError as err:
        raise _EditFailure(
            "not_a_directory", f"A parent component of {rel!r} is not a directory."
        ) from err
    except OSError as err:
        raise _EditFailure("io_error", f"Cannot inspect {rel!r}.") from err
    if not stat.S_ISREG(st.st_mode):
        raise _EditFailure("not_regular_file", f"Path {rel!r} is not a regular file.")
    if st.st_size > MAX_EDIT_FILE_BYTES:
        raise _EditFailure(
            "content_too_large",
            f"File {rel!r} exceeds the {MAX_EDIT_FILE_BYTES}-byte edit limit;"
            " edit it in smaller pieces via Write.",
        )
    for name, text in (("old_text", old_text), ("new_text", new_text)):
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
    count = original.count(old_text)
    if count == 0:
        message = (
            "old_text was not found in the file (0 matches); the file is"
            " unchanged. Read the file and copy the exact text verbatim,"
            " including whitespace and indentation, together with enough"
            " surrounding lines to anchor the edit."
        )
        if "\r\n" in original:
            message += (
                " This file uses CRLF line endings: Read hides the trailing"
                " \\r of each line, so a multi-line old_text must contain"
                " the \\r\\n breaks, or edit text within a single line."
            )
        raise _EditFailure("old_text_not_found", message)
    if count > 1:
        raise _EditFailure(
            "old_text_not_unique",
            f"old_text appears {count} times in the file; the file is"
            " unchanged. Extend old_text with surrounding lines so exactly"
            " one occurrence matches (Read the file first if unsure).",
        )
    updated = original.replace(old_text, new_text, 1)
    payload = updated.encode("utf-8")
    workspace._atomic_write(target, rel, payload, stat.S_IMODE(st.st_mode))
    workspace.record_change(rel, "modified")
    return {"path": rel, "bytes": len(payload), "change": "modified"}
