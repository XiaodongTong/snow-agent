"""Per-workspace input history for the chat editor, kept across sessions."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .agent_images import images_of
from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml

#: Sent drafts a workspace keeps for ``↑`` / ``↓`` recall and ctrl+r.
INPUT_HISTORY_LIMIT = 200
#: All workspaces share one append-only file. Once it grows past the former
#: line count it is cut back to the latter, newest lines first kept.
_INPUT_HISTORY_COMPACT_OVER = 5000
_INPUT_HISTORY_KEEP = 2000


def _history_path() -> Path:
    return resolve_config_dir() / "input-history.jsonl"


def _workspace_key(workspace: Path) -> str:
    return os.path.normcase(str(Path(workspace).expanduser().resolve()))


def load_input_history(workspace: Path) -> list[str]:
    """The workspace's sent drafts, oldest first, at most ``INPUT_HISTORY_LIMIT``.

    Unreadable files and unparsable lines (a torn write, foreign content)
    are skipped: recall is a convenience and never blocks the chat.
    """
    path = _history_path()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")[:-1]
    except OSError:
        return []
    key = _workspace_key(workspace)
    texts: list[str] = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or os.path.normcase(str(record.get("project"))) != key:
            continue
        text = record.get("text")
        if isinstance(text, str) and text.strip() and (not texts or texts[-1] != text):
            texts.append(text)
    if len(lines) > _INPUT_HISTORY_COMPACT_OVER:
        try:
            atomic_write_yaml(path, "\n".join(lines[-_INPUT_HISTORY_KEEP:]) + "\n")
        except OSError:
            pass
    return texts[-INPUT_HISTORY_LIMIT:]


def append_input_history(workspace: Path, text: str) -> None:
    """Add a draft the user sent or cleared.

    A draft carrying image attachments is left out: its labels are useless
    without the image data, which stays in the session.
    """
    if not text.strip() or images_of(text):
        return
    line = json.dumps({"project": _workspace_key(workspace), "text": text})
    path = _history_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        return
