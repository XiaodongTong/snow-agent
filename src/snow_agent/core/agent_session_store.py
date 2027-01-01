"""Persistent storage engine for built-in agent sessions.

SQLite holds the index into sessions/<id>.jsonl. Writers synchronize message
bytes before committing the turn metadata and index. One process at a time may write or delete a
session; the kernel releases the lock automatically when the holder dies.
Diagnostic logging carries ids and counts only — never message bodies.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
from collections.abc import Collection, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from .agent_context import cut_points
from .agent_evidence import EvidencePolicy
from .agent_recovery import PendingRequest, decode_pending, encode_pending
from .agent_session_codec import (
    count_tool_calls,
    derive_session_summary,
    derive_session_title,
    derive_turn_preview,
    deserialize_thinking,
    message_to_public_dict,
    serialize_message,
    serialize_thinking,
    validate_session_id,
)
from .agent_session_jsonl import (
    buddy_history_path,
    history_path,
    indexed_lines,
    indexed_write,
    read_messages,
)
from .agent_session_lock import LOCK_DIRNAME
from .agent_session_lock import SessionLock as SessionLock
from .agent_session_lock import is_session_locked as is_session_locked
from .agent_session_schema import (
    backup_session_db,
    enable_session_wal,
    ensure_supported_version,
    initialize_session_schema,
    next_seq,
)
from .agent_session_worktree import encode_worktree_json, row_worktree
from .agent_session_worktree import update_session_workspace as _update_session_workspace
from .agent_summary import Checkpoint, validate_summary
from .agent_unfinished import UnfinishedTurn, read_unfinished
from .config import resolve_config_dir
from .errors import SnowError
from .logutil import log_event
from .model_messages import NeutralMessage

DB_FILENAME = "agent_sessions.sqlite3"
FREQUENT_MODEL_LIMIT = 6

#: Cursor document version for keyset pagination.
_CURSOR_VERSION = 1
_CWD_FILTER = "path_key(cwd) = path_key(?)" if os.name == "nt" else "cwd = ?"



def now_iso() -> str:
    """UTC ISO-8601 with second precision, the store-wide timestamp format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class SessionRecord:
    """One session's listing / metadata view."""

    session_id: str
    seq: int
    cwd: str
    model_id: str
    thinking: Any | None
    title: str | None
    summary: str | None
    turn_count: int
    message_count: int
    created_at: str
    updated_at: str
    active: bool = False
    worktree: dict[str, Any] | None = None


@dataclass(frozen=True)
class TurnRecord:
    """One finished turn's summary row."""

    turn_no: int
    model_id: str
    thinking: Any | None
    user_preview: str
    reply_preview: str
    tool_call_count: int
    files: tuple[dict[str, str], ...]
    created_at: str
    files_incomplete: bool = False


@dataclass(frozen=True)
class BuddyReply:
    """An archived reply, either attached to a chat or inherited by a fork."""

    name: str
    question: str | None
    reply: str
    buddy_id: str | None = None
    event_id: int | None = None
    model_id: str | None = None
    inline_position: int = 0


@dataclass(frozen=True)
class ReplayTurn:
    """Display data for one completed turn, with neutral history as a fallback."""

    messages: tuple[NeutralMessage, ...]
    files: tuple[dict[str, str], ...]
    transcript: str | None
    buddy: BuddyReply | None = None
    files_incomplete: bool = False


def _with_buddy_replies(turns, replies, fork) -> tuple[ReplayTurn, ...]:
    """Insert side blocks only in the display stream, never the parent's model history."""
    try:
        inherited = {
            int(n): BuddyReply(**item)
            for n, item in (json.loads(fork[0]) if fork else {}).items()
        }
    except (AttributeError, ValueError, TypeError) as err:
        raise _corrupt("Invalid fork presentation data.") from err
    after: dict[int, list[ReplayTurn]] = {}
    for row in replies:
        block = BuddyReply(
            row["name"], row["question"], row["reply"], row["buddy_id"], row["id"], row["model_id"],
            row["inline_position"],
        )
        after.setdefault(row["after_turn"], []).append(ReplayTurn((), (), None, block))
    result = after.pop(0, [])
    for number, turn in enumerate(turns, 1):
        if item := inherited.get(number):
            turn = ReplayTurn(turn.messages, (), None, item)
        result.append(turn)
        result.extend(after.get(number, ()))
    return tuple(result)


@dataclass(frozen=True)
class LoadedSession:
    """A session's full persisted state, ready to feed a new AgentSession."""

    session_id: str
    cwd: str
    model_id: str
    thinking: Any | None
    title: str | None
    summary: str | None
    turn_count: int
    message_count: int
    created_at: str
    updated_at: str
    messages: tuple[NeutralMessage, ...] = field(default=())
    turns: tuple[ReplayTurn, ...] = ()
    pending: PendingRequest | None = None
    checkpoint: Checkpoint | None = None
    worktree: dict[str, Any] | None = None
    unfinished: UnfinishedTurn | None = None


def _session_title(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Old sessions can lack a title. Derive one on read without a backfill."""
    if row["title"] and row["title"].strip():
        return row["title"]
    sid = row["session_id"]
    first = conn.execute(
        "SELECT user_preview FROM session_turns WHERE session_id=? AND turn_no=1", (sid,),
    ).fetchone()
    if first and first[0].strip():
        return derive_session_title(first[0]) or first[0]
    unfinished = read_unfinished(conn, sid)
    if unfinished:
        return derive_session_title(unfinished.request.user_text) or sid
    return sid


def _file_fields(raw: str) -> dict[str, Any]:
    rows = json.loads(raw or "[]")
    return {
        "files": tuple(item for item in rows if isinstance(item, dict)),
        "files_incomplete": "files_incomplete" in rows,
    }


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


# ---- store ------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelFavorites:
    pinned: tuple[str, ...] = ()
    ranked: tuple[str, ...] = ()

    @property
    def frequent(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.pinned + self.ranked))[:FREQUENT_MODEL_LIMIT]


def _model_pins(
    conn: sqlite3.Connection, key: str, available: Collection[str]
) -> tuple[str, ...]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is None:
        return ()
    pins = json.loads(row["value"])
    if not isinstance(pins, list) or not all(isinstance(item, str) for item in pins):
        raise ValueError("Invalid model pins")
    return tuple(dict.fromkeys(item for item in pins if item in available))[:FREQUENT_MODEL_LIMIT]


def encode_cursor(updated_at: str, seq: int, cwd: str | None) -> str:
    doc = {"v": _CURSOR_VERSION, "updated_at": updated_at, "seq": seq, "cwd": cwd}
    raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(token: str, cwd: str | None) -> tuple[str, int]:
    """Decode a pagination cursor; a damaged or mismatched one is a CLI error."""
    try:
        padded = token + "=" * (-len(token) % 4)
        doc = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeDecodeError) as err:
        raise SnowError(
            "invalid_option_value",
            "The --cursor token could not be decoded.",
            next_steps=("Rerun 'snow-agent agent sessions list' without --cursor.",),
        ) from err
    if not isinstance(doc, dict) or doc.get("v") != _CURSOR_VERSION:
        raise SnowError(
            "invalid_option_value",
            "The --cursor token is not a session listing cursor.",
            next_steps=("Rerun 'snow-agent agent sessions list' without --cursor.",),
        )
    cursor_cwd = doc.get("cwd")
    if cursor_cwd != cwd and not (
        os.name == "nt" and isinstance(cursor_cwd, str) and cwd
        and os.path.normcase(cursor_cwd) == os.path.normcase(cwd)
    ):
        raise SnowError(
            "invalid_option_value",
            "The --cursor token belongs to a different --cwd filter.",
            next_steps=(
                "Rerun the listing with the --cwd value (or no --cwd) that"
                " produced the cursor.",
            ),
        )
    updated_at = doc.get("updated_at")
    seq = doc.get("seq")
    if not isinstance(updated_at, str) or not isinstance(seq, int) or isinstance(seq, bool):
        raise SnowError(
            "invalid_option_value",
            "The --cursor token is damaged.",
            next_steps=("Rerun 'snow-agent agent sessions list' without --cursor.",),
        )
    return updated_at, seq


class SessionStore:
    """JSONL message history and its SQLite index."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(resolve_config_dir(base_dir))
        self.db_path = self.base_dir / DB_FILENAME
        self.lock_dir = self.base_dir / LOCK_DIRNAME

    # ---- layout and connections ------------------------------------------------

    def ensure_layout(self) -> None:
        """Configuration dir and lock dir exist with owner-only permissions."""
        self.base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fs.chmod_private(self.base_dir, 0o700)
            fs.chmod_private(self.lock_dir, 0o700)
        except OSError:
            pass

    def connect(self) -> sqlite3.Connection:
        """A configured WAL connection; the database file is created 0600."""
        self.ensure_layout()
        fresh = not self.db_path.exists()
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        if os.name == "nt":
            conn.create_function("path_key", 1, fs.path_key, deterministic=True)
        try:
            enable_session_wal(conn)
        except BaseException:
            conn.close()
            raise
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        if fresh:
            try:
                fs.chmod_private(self.db_path, 0o600)
            except OSError:
                pass
        return conn

    def init(self) -> None:
        """Create or validate the schema once per store use."""
        conn = self.connect()
        try:
            initialize_session_schema(conn, self.db_path)
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        """Lazy creation / version gate before any write path."""
        self.init()

    def _open_read(self) -> sqlite3.Connection | None:
        """A validated connection for reads, or ``None`` when the store is absent.

        Pure reads never create the database: listing an empty configuration
        directory stays free of side effects. An existing file is version-
        checked (and its tables created when it is still an empty shell).
        """
        if not self.db_path.exists():
            return None
        conn = self.connect()
        try:
            initialize_session_schema(conn, self.db_path)
        except BaseException:
            conn.close()
            raise
        return conn

    # ---- write paths -------------------------------------------------------------

    def set_model_pin(
        self, config_path: Path, available: Collection[str], model_id: str, *, pinned: bool
    ) -> tuple[str, ...]:
        """Merge a single pin change with other chats' changes under the write lock."""
        if model_id not in available:
            raise ValueError("Unknown model")
        key = f"model_pins:{fs.path_key(config_path)}"
        self._ensure_schema()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_supported_version(conn, self.db_path)
            pins = _model_pins(conn, key, available)
            if pinned == (model_id in pins):
                return pins
            if pinned:
                if len(pins) >= FREQUENT_MODEL_LIMIT:
                    raise SnowError(
                        "model_pins_full", f"Unstar one of the {FREQUENT_MODEL_LIMIT} models first."
                    )
                pins += (model_id,)
            else:
                pins = tuple(item for item in pins if item != model_id)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(pins)),
            )
            return pins

    def save_unfinished_turn(
        self, session_id: str, *, cwd: str, unfinished: UnfinishedTurn,
        worktree: dict[str, Any] | None = None,
    ) -> None:
        """Replace the last safe boundary without advancing committed counts."""
        self._save_request(
            session_id, cwd, unfinished.model_id, unfinished.thinking, unfinished.request,
            worktree, unfinished,
        )

    def save_pending_request(
        self, session_id: str, cwd: str, model_id: str, thinking: Any,
        pending: PendingRequest | None, *, worktree: dict[str, Any] | None = None,
    ) -> None:
        """Store a quota pause under the controller's session lock."""
        if pending is None:
            self._discard_request(session_id, unfinished=False)
        else:
            self._save_request(session_id, cwd, model_id, thinking, pending, worktree)

    def _save_request(
        self, session_id: str, cwd: str, model_id: str, thinking: Any,
        request: PendingRequest, worktree: dict[str, Any] | None,
        unfinished: UnfinishedTurn | None = None,
    ) -> None:
        # The two types of recovery are mutually exclusive. Switching between
        # them must leave a complete request even if the process stops mid-write.
        validate_session_id(session_id)
        payload = unfinished.encode() if unfinished else encode_pending(request)
        reply = request.latest_reply()
        summary = derive_session_summary(reply, request.files) if reply or request.files else None
        now = now_iso()
        try:
            with closing(self.connect()) as conn, conn:
                initialize_session_schema(conn, self.db_path)
                conn.execute("BEGIN IMMEDIATE")
                ensure_supported_version(conn, self.db_path)
                changed = conn.execute(
                    "UPDATE sessions SET model_id=?, thinking_json=?, updated_at=?,"
                    " summary=COALESCE(?,summary) WHERE session_id=?",
                    (model_id, serialize_thinking(thinking), now, summary, session_id),
                )
                if not changed.rowcount:
                    conn.execute(
                        "INSERT INTO sessions(session_id, seq, cwd, model_id, thinking_json,"
                        " title, summary, created_at, updated_at, worktree_json)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            session_id, next_seq(conn), str(Path(cwd).resolve()), model_id,
                            serialize_thinking(thinking),
                            derive_session_title(request.user_text) or session_id, summary,
                            now, now, encode_worktree_json(worktree),
                        ),
                    )
                if unfinished:
                    conn.execute(
                        "DELETE FROM session_pending_requests WHERE session_id=?", (session_id,)
                    )
                    conn.execute(
                        "INSERT INTO session_unfinished_turns VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(session_id) DO UPDATE SET state=excluded.state,"
                        " payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                        (session_id, unfinished.state, payload, unfinished.created_at or now, now),
                    )
                else:
                    conn.execute(
                        "DELETE FROM session_unfinished_turns WHERE session_id=?", (session_id,)
                    )
                    conn.execute(
                        "INSERT INTO session_pending_requests VALUES (?, ?)"
                        " ON CONFLICT(session_id) DO UPDATE SET payload_json=excluded.payload_json",
                        (session_id, payload),
                    )
        except sqlite3.Error as err:
            raise SnowError(
                "session_persist_failed", "The model request recovery state could not be saved.",
                details={"session_id": session_id},
            ) from err

    def discard_unfinished_turn(self, session_id: str) -> bool:
        """Discard a boundary explicitly. Return whether a saved session remains."""
        return self._discard_request(session_id, unfinished=True)

    def _discard_request(self, session_id: str, *, unfinished: bool) -> bool:
        validate_session_id(session_id)
        table = "session_unfinished_turns" if unfinished else "session_pending_requests"
        try:
            with closing(self.connect()) as conn, conn:
                initialize_session_schema(conn, self.db_path)
                conn.execute("BEGIN IMMEDIATE")
                ensure_supported_version(conn, self.db_path)
                deleted = conn.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
                if deleted.rowcount:
                    conn.execute(
                        "DELETE FROM sessions WHERE session_id=? AND turn_count=0 AND NOT EXISTS"
                        " (SELECT 1 FROM buddy_threads WHERE session_id=sessions.session_id)",
                        (session_id,),
                    )
                    last = conn.execute(
                        "SELECT reply_preview, files_json FROM session_turns"
                        " WHERE session_id=? ORDER BY turn_no DESC LIMIT 1", (session_id,),
                    ).fetchone()
                    summary = (
                        derive_session_summary(last[0], _file_fields(last[1])["files"])
                        if last else None
                    )
                    conn.execute(
                        "UPDATE sessions SET summary=? WHERE session_id=?", (summary, session_id)
                    )
                return conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id=?", (session_id,)
                ).fetchone() is not None
        except sqlite3.Error as err:
            raise SnowError(
                "session_persist_failed", "The saved request could not be discarded.",
                details={"session_id": session_id},
            ) from err

    @staticmethod
    def _write_checkpoint(conn, session_id, checkpoint: Checkpoint, messages) -> None:
        if checkpoint.end not in cut_points(messages):
            raise _corrupt("Invalid summary boundary.", session_id)
        conn.execute(
            "INSERT INTO session_checkpoints VALUES (?, 1, ?, ?, ?)"
            " ON CONFLICT(session_id) DO UPDATE SET format_version=1,"
            " covered=excluded.covered, summary_json=excluded.summary_json, digest=excluded.digest",
            (session_id, checkpoint.end, checkpoint.text, checkpoint.digest(session_id, messages)),
        )

    @staticmethod
    def _read_checkpoint(row, session_id, messages) -> Checkpoint | None:
        if row is None or row["format_version"] != 1:
            return None
        end = row["covered"]
        if type(end) is not int or end not in cut_points(messages):
            return None
        try:
            checkpoint = Checkpoint(end, validate_summary(row["payload"].decode(), end))
        except (ValueError, TypeError, RecursionError):
            return None
        valid = checkpoint.digest(session_id, messages).encode() == row["checksum"]
        try:
            return checkpoint.checked(messages, EvidencePolicy()) if valid else None
        except (ValueError, TypeError, RecursionError):
            return None

    def save_checkpoint(self, session_id, checkpoint: Checkpoint, messages) -> None:
        """Manual compaction under the open session lock. Never touch list metadata."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ensure_supported_version(conn, self.db_path)
            row = conn.execute(
                "SELECT message_count FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None or row[0] != len(messages):
                raise _corrupt("Session history changed before compaction.", session_id)
            self._write_checkpoint(conn, session_id, checkpoint, messages)
            conn.execute("COMMIT")
        except sqlite3.Error as err:
            raise SnowError("session_persist_failed", "Could not save the summary.") from err
        finally:
            conn.close()

    def commit_turn(
        self,
        *,
        session_id: str,
        cwd: str,
        model_id: str,
        thinking: Any | None,
        user_text: str,
        reply: str,
        files: Any,
        delta_messages: Any,
        files_incomplete: bool = False,
        buddy_positions: tuple[tuple[int, int], ...] = (),
        checkpoint: Checkpoint | None = None,
        history: tuple[NeutralMessage, ...] = (),
        transcript: str | None = None,
        worktree: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically append one finished turn; returns its stored counters.

        Sync the new message bytes before publishing the turn, its index
        and optional transcript in one transaction.
        """
        validate_session_id(session_id)
        delta = tuple(delta_messages or ())
        if len(delta) < 2:
            raise _corrupt(
                "A finished turn must carry at least the user message and the"
                " final assistant message.",
                session_id,
            )
        # v8 readers and forks retain the array and only expose dicts as files.
        # A non-path marker also survives turns with no attributed paths.
        files_json = json.dumps(
            [
                {"path": str(item.get("path", "")), "change": str(item.get("change", ""))}
                for item in (files or ())
                if isinstance(item, dict)
            ] + (["files_incomplete"] if files_incomplete else []),
            ensure_ascii=False,
        )
        thinking_json = serialize_thinking(thinking)
        summary = derive_session_summary(reply, files)
        title = derive_session_title(user_text)
        now = now_iso()
        self._ensure_schema()
        conn = self.connect()
        try:
            with indexed_write(conn, self.base_dir) as writer:
                ensure_supported_version(conn, self.db_path)
                row = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    seq = next_seq(conn)
                    conn.execute(
                        "INSERT INTO sessions(session_id, seq, cwd, model_id,"
                        " thinking_json, title, summary, turn_count,"
                        " message_count, created_at, updated_at, worktree_json)"
                        " VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                        (
                            session_id, seq, str(Path(cwd).resolve()), model_id,
                            thinking_json, title, summary, now, now,
                            encode_worktree_json(worktree),
                        ),
                    )
                    turn_count = 0
                    message_count = 0
                else:
                    self._check_counts(conn, session_id, row)
                    turn_count = int(row["turn_count"])
                    message_count = int(row["message_count"])
                    conn.execute(
                        "UPDATE sessions SET title = CASE WHEN title IS NULL AND turn_count=0"
                        " THEN ? ELSE title END, model_id = ?, thinking_json = ?,"
                        " summary = ?, updated_at = ? WHERE session_id = ?",
                        (title, model_id, thinking_json, summary, now, session_id),
                    )
                turn_no = turn_count + 1
                conn.execute(
                    "INSERT INTO session_turns(session_id, turn_no, model_id,"
                    " thinking_json, user_preview, reply_preview,"
                    " tool_call_count, files_json, created_at)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        turn_no,
                        model_id,
                        thinking_json,
                        derive_turn_preview(user_text),
                        derive_turn_preview(reply),
                        count_tool_calls(delta),
                        files_json,
                        now,
                    ),
                )
                if transcript is not None:
                    conn.execute(
                        "INSERT INTO session_turn_transcripts VALUES (?, ?, ?)",
                        (session_id, turn_no, transcript),
                    )
                writer.append(
                    session_id, message_count,
                    ((turn_no, msg.role, now, serialize_message(msg)) for msg in delta),
                )
                conn.execute(
                    "UPDATE sessions SET turn_count = ?, message_count = ?"
                    " WHERE session_id = ?",
                    (turn_no, message_count + len(delta), session_id),
                )
                if buddy_positions:
                    conn.executemany(
                        "UPDATE buddy_turns SET inline_position=? WHERE id=? AND after_turn=?"
                        " AND buddy_id IN (SELECT buddy_id FROM buddy_threads WHERE session_id=?)",
                        ((position, event_id, turn_count, session_id)
                         for position, event_id in buddy_positions if 0 < position < len(delta)),
                    )
                    conn.executemany(
                        "UPDATE buddy_turns SET after_turn=?, inline_position=0"
                        " WHERE id=? AND after_turn=?"
                        " AND buddy_id IN (SELECT buddy_id FROM buddy_threads WHERE session_id=?)",
                        ((turn_no, event_id, turn_count, session_id)
                         for position, event_id in buddy_positions if position >= len(delta)),
                    )
                if checkpoint is not None:
                    if len(history) != message_count + len(delta):
                        raise _corrupt("Unexpected summary history length.", session_id)
                    self._write_checkpoint(conn, session_id, checkpoint, history)
                conn.execute(
                    "DELETE FROM session_pending_requests WHERE session_id=?", (session_id,)
                )
                conn.execute(
                    "DELETE FROM session_unfinished_turns WHERE session_id=?", (session_id,)
                )
        except sqlite3.Error as err:
            raise SnowError(
                "session_persist_failed",
                "Writing the finished turn to the built-in agent session store"
                f" failed: {err}",
                next_steps=(
                    "Check disk space and permissions on the snow-agent"
                    " configuration directory, then retry.",
                ),
                details={"session_id": session_id},
            ) from err
        except OSError as err:
            raise SnowError(
                "session_persist_failed",
                f"Writing the session store failed: {err}",
                next_steps=(
                    "Check disk space and permissions on the snow-agent"
                    " configuration directory, then retry.",
                ),
                details={"session_id": session_id},
            ) from err
        finally:
            conn.close()
        log_event(
            "agent_session_committed",
            session_id=session_id,
            turn_no=turn_no,
            message_count=message_count + len(delta),
        )
        return {
            "session_id": session_id,
            "turn_no": turn_no,
            "message_count": message_count + len(delta),
            "turn_count": turn_no,
            "summary": summary,
        }

    def update_turn_transcript(self, session_id: str, turn_no: int, rendered: str) -> None:
        """Persist or update a rendered transcript for a committed turn."""
        conn = self.connect()
        try:
            ensure_supported_version(conn, self.db_path)
            conn.execute(
                "INSERT INTO session_turn_transcripts (session_id, turn_no, rendered)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(session_id, turn_no) DO UPDATE SET rendered = excluded.rendered",
                (session_id, turn_no, rendered),
            )
        finally:
            conn.close()

    def _check_counts(self, conn: sqlite3.Connection, session_id: str, row: sqlite3.Row) -> None:
        """The stored counters must match the rows they count, else corrupt."""
        max_turn = conn.execute(
            "SELECT MAX(turn_no) AS value FROM session_turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()["value"]
        max_msg = conn.execute(
            "SELECT MAX(msg_index) AS value FROM session_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()["value"]
        max_msg = max_msg if max_msg is not None else -1
        counts_ok = (
            (max_turn or 0) == int(row["turn_count"])
            and max_msg == int(row["message_count"]) - 1
        )
        if not counts_ok:
            raise _corrupt(
                "The session's stored counters do not match its turn and"
                " message rows.",
                session_id,
            )

    def update_session_model(
        self, session_id: str, model_id: str, thinking: Any | None
    ) -> None:
        """Persist a model / thinking switch for an already stored session."""
        validate_session_id(session_id)
        thinking_json = serialize_thinking(thinking)
        now = now_iso()
        self._ensure_schema()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ensure_supported_version(conn, self.db_path)
                cursor = conn.execute(
                    "UPDATE sessions SET model_id = ?, thinking_json = ?,"
                    " updated_at = ? WHERE session_id = ?",
                    (model_id, thinking_json, now, session_id),
                )
                if cursor.rowcount == 0:
                    raise SnowError(
                        "session_not_found",
                        f"Built-in agent session {session_id} does not exist.",
                        next_steps=(
                            "Run 'snow-agent agent sessions list' to see saved"
                            " sessions.",
                        ),
                        details={"session_id": session_id},
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as err:
            raise SnowError(
                "session_persist_failed",
                f"Updating the session model failed: {err}",
                next_steps=(
                    "Check disk space and permissions on the snow-agent"
                    " configuration directory, then retry.",
                ),
                details={"session_id": session_id},
            ) from err
        finally:
            conn.close()

    def update_session_workspace(
        self, session_id: str, cwd: str, worktree: dict[str, Any] | None
    ) -> None:
        _update_session_workspace(self, session_id, cwd, worktree)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        """Delete one session under its exclusive lock; removes the lock file."""
        validate_session_id(session_id)
        self._ensure_schema()
        lock = SessionLock(session_id, base_dir=self.base_dir)
        lock.acquire(mode="delete")
        try:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    ensure_supported_version(conn, self.db_path)
                    buddy_ids = [
                        row["buddy_id"]
                        for row in conn.execute(
                            "SELECT buddy_id FROM buddy_threads WHERE session_id = ?",
                            (session_id,),
                        ).fetchall()
                    ]
                    cursor = conn.execute(
                        "DELETE FROM sessions WHERE session_id = ?", (session_id,)
                    )
                    if cursor.rowcount == 0:
                        raise SnowError(
                            "session_not_found",
                            f"Built-in agent session {session_id} does not exist.",
                            next_steps=(
                                "Run 'snow-agent agent sessions list' to see"
                                " saved sessions.",
                            ),
                            details={"session_id": session_id},
                        )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
            paths = [history_path(self.base_dir, session_id)]
            paths.extend(paths[0].parent.glob(f"partial-{session_id}-*.jsonl"))
            paths.extend(buddy_history_path(self.base_dir, bid) for bid in buddy_ids)
            failed: tuple[Path, OSError] | None = None
            for path in paths:
                try:
                    if fs.is_symlink_or_junction(path.parent):
                        raise OSError("Unexpected session directory symlink")
                    path.unlink(missing_ok=True)
                except OSError as err:
                    if failed is None:
                        failed = (path, err)
            if failed is not None:
                path, err = failed
                raise SnowError(
                    "session_persist_failed",
                    "The index was deleted but the session JSONL could not be removed.",
                    details={"session_id": session_id, "path": str(path)},
                ) from err
            if os.name == "nt":
                lock.release()
            fs.unlink_lock(lock.path)
        finally:
            lock.release()
        log_event("agent_session_deleted", session_id=session_id)
        return {"deleted": True, "session_id": session_id}

    # ---- read paths ---------------------------------------------------------------

    def model_favorites(self, config_path: Path, available: Collection[str]) -> ModelFavorites:
        """Count committed turns across workspaces, breaking ties by last use."""
        conn = self._open_read()
        if conn is None:
            return ModelFavorites()
        with closing(conn):
            pins = _model_pins(conn, f"model_pins:{fs.path_key(config_path)}", available)
            ranked = []
            for row in conn.execute(
                "SELECT model_id FROM session_turns LEFT JOIN session_forks USING(session_id)"
                " WHERE turn_no > COALESCE(inherited_turns, 0) GROUP BY model_id"
                " ORDER BY COUNT(*) DESC, MAX(turn_id) DESC"
            ):
                if row["model_id"] in available:
                    ranked.append(row["model_id"])
                    if len(ranked) == FREQUENT_MODEL_LIMIT:
                        break
            return ModelFavorites(pins, tuple(ranked))

    def has_pending_request(self, session_id: str) -> bool:
        """Check for a paused model request without loading the conversation."""
        validate_session_id(session_id)
        conn = self._open_read()
        if conn is None:
            return False
        try:
            return conn.execute(
                "SELECT 1 FROM session_pending_requests WHERE session_id=?", (session_id,)
            ).fetchone() is not None
        finally:
            conn.close()

    def get_session_meta(self, session_id: str) -> SessionRecord | None:
        """One session's metadata view, or ``None`` when it does not exist."""
        validate_session_id(session_id)
        conn = self._open_read()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._session_record(conn, row) if row is not None else None
        finally:
            conn.close()

    def jsonl_range(self, session_id: str, start: int, end: int) -> Iterator[str]:
        """Stream original JSONL records in the committed range [start, end)."""
        validate_session_id(session_id)
        if not 0 <= start <= end:
            raise ValueError("Invalid session message range.")
        conn = self._open_read()
        if conn is None:
            raise self._missing(session_id)
        with closing(conn):
            rows = conn.execute(
                "SELECT * FROM session_messages WHERE session_id=?"
                " AND msg_index>=? AND msg_index<? ORDER BY msg_index",
                (session_id, start, end),
            )
            for _, raw in indexed_lines(
                self.base_dir, session_id, rows, start=start, count=end - start,
            ):
                yield raw

    def load_session(self, session_id: str, *, include_turns: bool = False) -> LoadedSession:
        """Load metadata and all messages, optionally grouped for chat replay."""
        validate_session_id(session_id)
        conn = self._open_read()
        if conn is None:
            raise self._missing(session_id)
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise self._missing(session_id)
            title = _session_title(conn, row)
            unfinished = read_unfinished(conn, session_id)
            checkpoint_row = conn.execute(
                "SELECT format_version, covered, CAST(summary_json AS BLOB) AS payload,"
                " CAST(digest AS BLOB) AS checksum FROM session_checkpoints WHERE session_id=?",
                (session_id,),
            ).fetchone()
            pending = conn.execute(
                "SELECT payload_json FROM session_pending_requests"
                " WHERE session_id=?", (session_id,)
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM session_messages"
                " WHERE session_id = ? ORDER BY msg_index",
                (session_id,),
            ).fetchall()
            messages = read_messages(
                self.base_dir, session_id, rows, start=0, count=row["message_count"],
            )
            turn_rows = (
                conn.execute(
                    "SELECT t.turn_no, t.files_json, s.rendered FROM session_turns t"
                    " LEFT JOIN session_turn_transcripts s USING (session_id, turn_no)"
                    " WHERE t.session_id = ? ORDER BY t.turn_no",
                    (session_id,),
                ).fetchall()
                if include_turns else ()
            )
            replies, fork = (), None
            if include_turns:
                replies = conn.execute(
                    "SELECT b.buddy_id, b.name, t.id, t.model_id, t.after_turn,"
                    " t.inline_position, t.question, t.reply"
                    " FROM buddy_threads b JOIN buddy_turns t USING(buddy_id)"
                    " WHERE b.session_id=? ORDER BY t.id", (session_id,),
                ).fetchall()
                fork = conn.execute(
                    "SELECT presentations_json FROM session_forks WHERE session_id=?",
                    (session_id,),
                ).fetchone()
        finally:
            conn.close()
        by_turn: dict[int, list[NeutralMessage]] = {}
        if include_turns:
            for item, message in zip(rows, messages, strict=True):
                by_turn.setdefault(item["turn_no"], []).append(message)
        return LoadedSession(
            session_id=session_id,
            cwd=row["cwd"],
            model_id=row["model_id"],
            thinking=self._thinking_of(row),
            title=title,
            unfinished=unfinished,
            summary=row["summary"],
            turn_count=int(row["turn_count"]),
            message_count=int(row["message_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            checkpoint=self._read_checkpoint(checkpoint_row, session_id, messages),
            pending=decode_pending(pending["payload_json"]) if pending is not None else None,
            worktree=row_worktree(row),
            messages=messages,
            turns=_with_buddy_replies((
                ReplayTurn(
                    messages=tuple(by_turn.get(item["turn_no"], ())),
                    **_file_fields(item["files_json"]),
                    transcript=item["rendered"],
                )
                for item in turn_rows
            ), replies, fork),
        )

    def latest_session_for_cwd(self, cwd: str) -> SessionRecord | None:
        """The most recently updated session bound to ``cwd`` (resolved)."""
        target = str(Path(cwd).resolve())
        conn = self._open_read()
        if conn is None:
            return None
        try:
            row = conn.execute(
                f"SELECT * FROM sessions WHERE {_CWD_FILTER}"
                " ORDER BY updated_at DESC, seq DESC LIMIT 1",
                (target,),
            ).fetchone()
            return self._session_record(conn, row) if row is not None else None
        finally:
            conn.close()

    def list_sessions(
        self,
        *,
        cwd: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One keyset page of the listing, newest activity first."""
        target = str(Path(cwd).resolve()) if cwd is not None else None
        where = ["1 = 1"]
        params: list[Any] = []
        if target is not None:
            where.append(_CWD_FILTER)
            params.append(target)
        if cursor is not None:
            updated_at, seq = decode_cursor(cursor, target)
            where.append("(updated_at < ? OR (updated_at = ? AND seq < ?))")
            params.extend([updated_at, updated_at, seq])
        conn = self._open_read()
        if conn is None:
            return {
                "sessions": [],
                "pagination": {"limit": limit, "has_more": False, "next_cursor": None},
            }
        try:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE " + " AND ".join(where)
                + " ORDER BY updated_at DESC, seq DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            records = [self._session_record(conn, row) for row in rows[:limit]]
        finally:
            conn.close()
        has_more = len(rows) > limit
        next_cursor = None
        if has_more and records:
            last = records[-1]
            next_cursor = encode_cursor(last.updated_at, last.seq, target)
        return {
            "sessions": records,
            "pagination": {
                "limit": limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
            },
        }

    def show_session(
        self, session_id: str, *, include_messages: bool = False, limit: int | None = None
    ) -> dict[str, Any]:
        """The ``sessions show`` payload: metadata, turns and optional messages."""
        validate_session_id(session_id)
        conn = self._open_read()
        if conn is None:
            raise self._missing(session_id)
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise self._missing(session_id)
            session = self._session_record(conn, row)
            unfinished = read_unfinished(conn, session_id)
            pending_row = conn.execute(
                "SELECT payload_json FROM session_pending_requests"
                " WHERE session_id=?", (session_id,)
            ).fetchone()
            turn_sql = (
                "SELECT * FROM session_turns WHERE session_id = ?"
                " ORDER BY turn_no DESC"
            )
            turn_rows = conn.execute(turn_sql, (session_id,)).fetchall()
            message_rows: list[sqlite3.Row] = []
            if include_messages:
                message_sql = (
                    "SELECT * FROM session_messages WHERE session_id = ?"
                    " ORDER BY msg_index DESC"
                )
                if limit is not None:
                    message_sql += " LIMIT ?"
                    message_rows = conn.execute(
                        message_sql, (session_id, limit)
                    ).fetchall()
                else:
                    message_rows = conn.execute(message_sql, (session_id,)).fetchall()
                message_rows.reverse()
                total = row["message_count"]
                count = min(total, limit) if limit is not None else total
                messages = read_messages(
                    self.base_dir, session_id, message_rows, start=total - count, count=count,
                )
        finally:
            conn.close()
        if limit is not None:
            turn_rows = turn_rows[:limit]
        turns = tuple(
            TurnRecord(
                turn_no=int(item["turn_no"]),
                model_id=item["model_id"],
                thinking=self._thinking_json(item["thinking_json"]),
                user_preview=item["user_preview"],
                reply_preview=item["reply_preview"],
                tool_call_count=int(item["tool_call_count"]),
                **_file_fields(item["files_json"]),
                created_at=item["created_at"],
            )
            for item in reversed(turn_rows)
        )
        payload: dict[str, Any] = {
            "session": session,
            "turns": turns,
        }
        if unfinished is not None:
            payload["unfinished"] = unfinished.public()
        if pending_row is not None:
            payload["recovery"] = decode_pending(pending_row["payload_json"]).recovery.public()
        if include_messages:
            payload["messages"] = tuple(
                {
                    "msg_index": int(item["msg_index"]),
                    "turn_no": int(item["turn_no"]),
                    **message_to_public_dict(message),
                    "created_at": item["created_at"],
                }
                for item, message in zip(message_rows, messages, strict=True)
            )
        return payload

    # ---- shared row helpers ---------------------------------------------------------

    @staticmethod
    def _missing(session_id: str) -> SnowError:
        return SnowError(
            "session_not_found",
            f"Built-in agent session {session_id} does not exist.",
            next_steps=(
                "Run 'snow-agent agent sessions list' to see saved sessions.",
            ),
            details={"session_id": session_id},
        )

    def _thinking_json(self, raw: str | None, session_id: str | None = None) -> Any:
        try:
            return deserialize_thinking(raw)
        except SnowError as err:
            if session_id is not None:
                err.details.setdefault("session_id", session_id)
            raise

    def _thinking_of(self, row: sqlite3.Row) -> Any:
        return self._thinking_json(row["thinking_json"], row["session_id"])

    def _session_record(self, conn: sqlite3.Connection, row: sqlite3.Row) -> SessionRecord:
        return SessionRecord(
            session_id=row["session_id"],
            seq=int(row["seq"]),
            cwd=row["cwd"],
            model_id=row["model_id"],
            thinking=self._thinking_of(row),
            title=_session_title(conn, row),
            summary=row["summary"],
            turn_count=int(row["turn_count"]),
            message_count=int(row["message_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            active=is_session_locked(row["session_id"], base_dir=self.base_dir),
            worktree=row_worktree(row),
        )

    def migration_backup(self, version: int) -> Path:
        """Snapshot the database only. JSONL messages are stored separately."""
        return backup_session_db(
            self.db_path, version, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
            self.connect,
        )
