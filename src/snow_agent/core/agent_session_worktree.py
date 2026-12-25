"""Pure dict persistence helpers for session worktree metadata.

Kept independent of :mod:`snow_agent.core.agent_worktree` so the session store
never forms an import cycle with worktree lock inspection.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_session_codec import validate_session_id
from .agent_session_schema import ensure_supported_version, initialize_session_schema
from .errors import SnowError


def encode_worktree_json(worktree: dict[str, Any] | None) -> str | None:
    """Serialize a plain worktree context dict to JSON, or ``None``."""
    if worktree is None:
        return None
    if not isinstance(worktree, dict):
        raise SnowError("invalid_arguments", "Worktree metadata must be a dictionary.")
    return json.dumps(worktree, ensure_ascii=False, sort_keys=True)


def decode_worktree_json(raw: str | None) -> dict[str, Any] | None:
    """Deserialize ``sessions.worktree_json`` back into a dict, or ``None``."""
    if raw is None or raw == "":
        return None
    try:
        loaded = json.loads(raw)
    except ValueError as err:
        raise SnowError("session_corrupt", "Stored worktree metadata is not valid JSON.") from err
    if not isinstance(loaded, dict):
        raise SnowError("session_corrupt", "Stored worktree metadata must be a JSON object.")
    return loaded


def row_worktree(row: sqlite3.Row) -> dict[str, Any] | None:
    """Extract and decode ``worktree_json`` from a ``sessions`` row if present."""
    if "worktree_json" not in row.keys():
        return None
    return decode_worktree_json(row["worktree_json"])


def update_session_workspace(
    store: Any, session_id: str, cwd: str, worktree: dict[str, Any] | None
) -> None:
    """Persist an in-place workspace / worktree switch for an already stored session."""
    validate_session_id(session_id)
    resolved_cwd = str(Path(cwd).resolve())
    wt_json = encode_worktree_json(worktree)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = store.connect()
    try:
        initialize_session_schema(conn, store.db_path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_supported_version(conn, store.db_path)
            cursor = conn.execute(
                "UPDATE sessions SET cwd = ?, worktree_json = ?, updated_at = ?"
                " WHERE session_id = ?",
                (resolved_cwd, wt_json, now, session_id),
            )
            if cursor.rowcount == 0:
                raise SnowError(
                    "session_not_found",
                    f"Built-in agent session {session_id} does not exist.",
                    next_steps=("Run 'snow-agent agent sessions list' to see saved sessions.",),
                    details={"session_id": session_id},
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as err:
        raise SnowError(
            "session_persist_failed",
            f"Updating the session workspace failed: {err}",
            next_steps=(
                "Check disk space and permissions on the snow-agent configuration directory.",
            ),
            details={"session_id": session_id},
        ) from err
    finally:
        conn.close()


__all__ = [
    "decode_worktree_json",
    "encode_worktree_json",
    "row_worktree",
    "update_session_workspace",
]
