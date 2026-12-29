"""Turn-prefix session forking: inspect completed turns and clone a prefix into a new session.

Forking copies turns ``1..K`` (metadata, rendered transcripts, raw JSONL messages,
compatible compaction checkpoint, and inherited Buddy presentations) into a fresh
independent session in one SQLite + JSONL transaction, leaving the source session
untouched on disk.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any

from .agent_context import cut_points
from .agent_models import ThinkingChoice
from .agent_session_codec import (
    derive_session_summary,
    derive_session_title,
    deserialize_message,
    new_session_id,
    serialize_thinking,
    validate_session_id,
)
from .agent_session_jsonl import indexed_lines, indexed_write, read_messages
from .agent_session_schema import ensure_supported_version, initialize_session_schema, next_seq
from .agent_session_store import SessionStore, now_iso
from .agent_summary import Checkpoint, validate_summary
from .errors import SnowError
from .model_messages import NeutralMessage

_FORK_TITLE_PREFIX = "Fork · "
_UNSET = object()


@dataclass(frozen=True)
class ForkTurnItem:
    """One completed turn offered by the ``/fork`` turn picker."""

    turn_no: int
    model_id: str
    user_preview: str
    reply_preview: str
    user_text: str
    reply_text: str
    tool_call_count: int
    files: tuple[dict[str, str], ...]
    created_at: str


@contextmanager
def _connection(store: SessionStore, *, write: bool = False):
    try:
        if not store.db_path.exists():
            yield None
            return
        with closing(store.connect()) as conn:
            initialize_session_schema(conn, store.db_path)
            if write:
                with indexed_write(conn, store.base_dir) as writer:
                    ensure_supported_version(conn, store.db_path)
                    yield conn, writer
            else:
                conn.execute("BEGIN")
                ensure_supported_version(conn, store.db_path)
                yield conn
    except (sqlite3.Error, OSError) as err:
        raise SnowError(
            "session_persist_failed" if write else "session_unavailable",
            "Could not fork session." if write else "Could not read session turns.",
        ) from err


def _corrupt(message: str, session_id: str | None = None) -> SnowError:
    details: dict[str, Any] = {}
    if session_id is not None:
        details["session_id"] = session_id
    return SnowError(
        "session_corrupt",
        message,
        next_steps=(
            "Inspect or remove the damaged session with"
            " 'snow-agent agent sessions delete <id>', or start a new session.",
        ),
        details=details,
    )


def _missing(session_id: str) -> SnowError:
    return SnowError(
        "session_not_found",
        f"Built-in agent session {session_id} does not exist.",
        next_steps=("Run 'snow-agent agent sessions list' to see saved sessions.",),
        details={"session_id": session_id},
    )


def _turn_files(raw: str | None) -> tuple[dict[str, str], ...]:
    return tuple(item for item in json.loads(raw or "[]") if isinstance(item, dict))


def _parse_presentations(
    raw: str | None, session_id: str
) -> dict[int, dict[str, Any]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("presentations must be an object")
        result: dict[int, dict[str, Any]] = {}
        for key, value in parsed.items():
            if not isinstance(value, dict):
                raise ValueError("presentation entry must be an object")
            result[int(key)] = value
        return result
    except (ValueError, TypeError) as err:
        raise _corrupt("Invalid fork presentation data.", session_id) from err


def _extract_turn_texts(
    turn_messages: Sequence[NeutralMessage],
    *,
    user_preview: str,
    reply_preview: str,
    buddy_item: dict[str, Any] | None = None,
) -> tuple[str, str]:
    user_msg = next((m for m in turn_messages if m.role == "user"), None)
    user_text = user_msg.display_text() if user_msg is not None else user_preview

    if buddy_item is not None and isinstance(buddy_item.get("reply"), str):
        reply_text = buddy_item["reply"]
    else:
        assistant_msg = next(
            (m for m in reversed(turn_messages) if m.role == "assistant"), None
        )
        reply_text = assistant_msg.display_text() if assistant_msg is not None else reply_preview
    return user_text, reply_text


def _fork_title(source_title: str | None, fallback: str) -> str:
    base = (source_title or "").strip()
    while base.startswith(_FORK_TITLE_PREFIX):
        base = base[len(_FORK_TITLE_PREFIX) :].strip()
    if not base:
        base = fallback.strip()
    return derive_session_title(f"{_FORK_TITLE_PREFIX}{base}")


def _check_source_counts(
    conn: sqlite3.Connection, session_id: str, row: sqlite3.Row
) -> None:
    max_turn = conn.execute(
        "SELECT MAX(turn_no) AS value FROM session_turns WHERE session_id = ?",
        (session_id,),
    ).fetchone()["value"]
    max_msg = conn.execute(
        "SELECT MAX(msg_index) AS value FROM session_messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()["value"]
    max_msg = max_msg if max_msg is not None else -1
    if (max_turn or 0) != int(row["turn_count"]) or max_msg != int(row["message_count"]) - 1:
        raise _corrupt(
            "The session's stored counters do not match its turn and message rows.",
            session_id,
        )


def _copy_checkpoint_if_valid(
    conn: sqlite3.Connection,
    *,
    source_id: str,
    target_id: str,
    checkpoint_row: sqlite3.Row | None,
    copied_messages: Sequence[NeutralMessage],
) -> None:
    """Copy a compaction checkpoint only when its range fits inside the forked prefix.

    The checkpoint digest binds ``session_id``, so a retained checkpoint is
    verified against ``source_id`` and re-signed for ``target_id``.
    """
    if checkpoint_row is None or checkpoint_row["format_version"] != 1:
        return
    covered = checkpoint_row["covered"]
    if type(covered) is not int or covered > len(copied_messages):
        return
    if covered not in cut_points(copied_messages):
        return
    try:
        summary_text = validate_summary(checkpoint_row["payload"].decode("utf-8"), covered)
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return
    checkpoint = Checkpoint(covered, summary_text)
    if checkpoint.digest(source_id, copied_messages).encode() != checkpoint_row["checksum"]:
        return
    conn.execute(
        "INSERT INTO session_checkpoints(session_id, format_version, covered,"
        " summary_json, digest) VALUES(?, 1, ?, ?, ?)",
        (target_id, covered, checkpoint.text, checkpoint.digest(target_id, copied_messages)),
    )


def list_fork_turns(store: SessionStore, session_id: str) -> tuple[ForkTurnItem, ...]:
    """Return completed turns ``1..N`` of ``session_id`` in chronological order."""
    validate_session_id(session_id)
    with _connection(store, write=False) as conn:
        if conn is None:
            return ()
        row = conn.execute(
            "SELECT turn_count, message_count FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None or int(row["turn_count"]) == 0:
            return ()
        turn_rows = conn.execute(
            "SELECT turn_no, model_id, user_preview, reply_preview,"
            " tool_call_count, files_json, created_at"
            " FROM session_turns WHERE session_id = ? ORDER BY turn_no",
            (session_id,),
        ).fetchall()
        if not turn_rows:
            return ()
        msg_rows = conn.execute(
            "SELECT * FROM session_messages WHERE session_id = ? ORDER BY msg_index",
            (session_id,),
        ).fetchall()
        messages = read_messages(
            store.base_dir, session_id, msg_rows, start=0, count=int(row["message_count"])
        )
        fork_row = conn.execute(
            "SELECT presentations_json FROM session_forks WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        presentations = _parse_presentations(
            fork_row["presentations_json"] if fork_row is not None else None, session_id
        )

    by_turn: dict[int, list[NeutralMessage]] = {}
    for msg_row, msg in zip(msg_rows, messages, strict=True):
        by_turn.setdefault(int(msg_row["turn_no"]), []).append(msg)

    items: list[ForkTurnItem] = []
    for turn_row in turn_rows:
        turn_no = int(turn_row["turn_no"])
        user_text, reply_text = _extract_turn_texts(
            by_turn.get(turn_no, ()),
            user_preview=turn_row["user_preview"],
            reply_preview=turn_row["reply_preview"],
            buddy_item=presentations.get(turn_no),
        )
        items.append(
            ForkTurnItem(
                turn_no=turn_no,
                model_id=turn_row["model_id"],
                user_preview=turn_row["user_preview"],
                reply_preview=turn_row["reply_preview"],
                user_text=user_text,
                reply_text=reply_text,
                tool_call_count=int(turn_row["tool_call_count"]),
                files=_turn_files(turn_row["files_json"]),
                created_at=turn_row["created_at"],
            )
        )
    return tuple(items)


def fork_session(
    store: SessionStore,
    source_session_id: str,
    turn_no: int,
    *,
    model_id: str | None = None,
    thinking: ThinkingChoice | None | Any = _UNSET,
) -> str:
    """Clone completed turns ``1..turn_no`` of ``source_session_id`` into a new session."""
    validate_session_id(source_session_id)
    target = new_session_id()
    now = now_iso()
    thinking_override = None if thinking is _UNSET else serialize_thinking(thinking)

    with _connection(store, write=True) as ctx:
        if ctx is None:
            raise _missing(source_session_id)
        conn, writer = ctx
        source = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (source_session_id,),
        ).fetchone()
        if source is None:
            raise _missing(source_session_id)

        total_turns = int(source["turn_count"])
        if total_turns == 0:
            raise SnowError("session_empty", "No completed turns to fork yet.")
        if type(turn_no) is not int or not (1 <= turn_no <= total_turns):
            raise SnowError(
                "invalid_arguments",
                f"Turn {turn_no} out of range (1–{total_turns}).",
            )
        _check_source_counts(conn, source_session_id, source)

        turn_rows = conn.execute(
            "SELECT turn_no, user_preview, reply_preview, files_json"
            " FROM session_turns WHERE session_id = ? AND turn_no <= ? ORDER BY turn_no",
            (source_session_id, turn_no),
        ).fetchall()
        if len(turn_rows) != turn_no or [int(r["turn_no"]) for r in turn_rows] != list(
            range(1, turn_no + 1)
        ):
            raise _corrupt("The session's turn index is incomplete.", source_session_id)

        msg_rows = conn.execute(
            "SELECT * FROM session_messages WHERE session_id = ? AND turn_no <= ?"
            " ORDER BY msg_index",
            (source_session_id, turn_no),
        ).fetchall()
        if not msg_rows:
            raise _corrupt("The session has no messages for the selected turns.", source_session_id)

        raw_records: list[tuple[int, str, str, str]] = []
        copied_messages: list[NeutralMessage] = []
        last_turn_messages: list[NeutralMessage] = []
        for msg_row, raw in indexed_lines(
            store.base_dir, source_session_id, msg_rows, start=0, count=len(msg_rows)
        ):
            msg = deserialize_message(raw, payload_version=msg_row["payload_version"])
            if msg.role != msg_row["role"]:
                raise _corrupt("Stored message role does not match its index.", source_session_id)
            row_turn = int(msg_row["turn_no"])
            raw_records.append((row_turn, msg_row["role"], msg_row["created_at"], raw))
            copied_messages.append(msg)
            if row_turn == turn_no:
                last_turn_messages.append(msg)

        fork_row = conn.execute(
            "SELECT source_buddy_id, inherited_turns, presentations_json"
            " FROM session_forks WHERE session_id = ?",
            (source_session_id,),
        ).fetchone()
        presentations = _parse_presentations(
            fork_row["presentations_json"] if fork_row is not None else None,
            source_session_id,
        )

        last_turn = turn_rows[-1]
        last_files = _turn_files(last_turn["files_json"])
        _, last_reply_text = _extract_turn_texts(
            last_turn_messages,
            user_preview=last_turn["user_preview"],
            reply_preview=last_turn["reply_preview"],
            buddy_item=presentations.get(turn_no),
        )
        title = _fork_title(
            source["title"], turn_rows[0]["user_preview"] or source_session_id
        )
        summary = derive_session_summary(last_reply_text, last_files)
        active_model = model_id if model_id is not None else source["model_id"]
        active_thinking_json = (
            source["thinking_json"] if thinking is _UNSET else thinking_override
        )

        conn.execute(
            "INSERT INTO sessions(session_id, seq, cwd, model_id, thinking_json, title,"
            " summary, turn_count, message_count, created_at, updated_at, worktree_json)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                target,
                next_seq(conn),
                source["cwd"],
                active_model,
                active_thinking_json,
                title,
                summary,
                turn_no,
                len(raw_records),
                now,
                now,
                source["worktree_json"],
            ),
        )
        conn.execute(
            "INSERT INTO session_turns(session_id, turn_no, model_id, thinking_json,"
            " user_preview, reply_preview, tool_call_count, files_json, created_at)"
            " SELECT ?, turn_no, model_id, thinking_json, user_preview, reply_preview,"
            " tool_call_count, files_json, created_at FROM session_turns"
            " WHERE session_id = ? AND turn_no <= ? ORDER BY turn_no",
            (target, source_session_id, turn_no),
        )
        conn.execute(
            "INSERT INTO session_turn_transcripts(session_id, turn_no, rendered)"
            " SELECT ?, turn_no, rendered FROM session_turn_transcripts"
            " WHERE session_id = ? AND turn_no <= ? ORDER BY turn_no",
            (target, source_session_id, turn_no),
        )
        writer.append(target, 0, raw_records)

        checkpoint_row = conn.execute(
            "SELECT format_version, covered, CAST(summary_json AS BLOB) AS payload,"
            " CAST(digest AS BLOB) AS checksum FROM session_checkpoints WHERE session_id = ?",
            (source_session_id,),
        ).fetchone()
        _copy_checkpoint_if_valid(
            conn,
            source_id=source_session_id,
            target_id=target,
            checkpoint_row=checkpoint_row,
            copied_messages=copied_messages,
        )

        if fork_row is not None:
            kept = {
                str(num): item
                for num, item in presentations.items()
                if num <= turn_no
            }
            if kept:
                conn.execute(
                    "INSERT INTO session_forks(session_id, source_buddy_id,"
                    " inherited_turns, presentations_json) VALUES(?, ?, ?, ?)",
                    (
                        target,
                        fork_row["source_buddy_id"],
                        min(int(fork_row["inherited_turns"]), turn_no),
                        json.dumps(kept, ensure_ascii=False),
                    ),
                )

    return target


def list_fork_turns_for(persistence: Any, session_id: str | None) -> tuple[ForkTurnItem, ...]:
    """Runtime adapter for ``list_fork_turns``."""
    store = getattr(persistence, "store", None)
    if store is None:
        raise SnowError("session_unavailable", "Saved sessions are not available here.")
    if not getattr(persistence, "persisted", False) or not session_id:
        return ()
    return list_fork_turns(store, session_id)


def fork_session_for(
    persistence: Any,
    session_id: str | None,
    turn_no: int,
    *,
    model_id: str,
    thinking: ThinkingChoice | None,
) -> str:
    """Runtime adapter for ``fork_session``."""
    store = getattr(persistence, "store", None)
    if store is None:
        raise SnowError("session_unavailable", "Saved sessions are not available here.")
    if not getattr(persistence, "persisted", False) or not session_id:
        raise SnowError("session_empty", "No completed turns to fork yet.")
    return fork_session(
        store,
        session_id,
        turn_no,
        model_id=model_id,
        thinking=thinking,
    )
