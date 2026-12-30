"""SQLite schema for the built-in agent's persistent sessions.

The store lives beside ``tasks.sqlite3`` but is a fully separate database
(``agent_sessions.sqlite3``); the delegated-task store and the built-in
session store never share tables, ids or locks. Version handling follows the
same contract as the task store: a higher stored version refuses every read
and write (``session_store_version_too_new``), and migrations must run inside
one ``BEGIN IMMEDIATE`` transaction each and take a consistent ``0600`` backup first.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import platform_fs as fs
from .agent_session_jsonl import indexed_write, migrate_buddy_messages, migrate_messages
from .errors import SnowError

SESSION_SCHEMA_VERSION = 8

_SESSION_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    cwd TEXT NOT NULL,
    model_id TEXT NOT NULL,
    thinking_json TEXT,
    title TEXT,
    summary TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    worktree_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated
    ON sessions(updated_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_cwd_updated
    ON sessions(cwd, updated_at DESC, seq DESC);
CREATE TABLE IF NOT EXISTS session_turns (
    turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL
        REFERENCES sessions(session_id) ON DELETE CASCADE,
    turn_no INTEGER NOT NULL,
    model_id TEXT NOT NULL,
    thinking_json TEXT,
    user_preview TEXT NOT NULL,
    reply_preview TEXT NOT NULL,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    files_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    UNIQUE(session_id, turn_no)
);
CREATE INDEX IF NOT EXISTS idx_session_turns_session
    ON session_turns(session_id, turn_no);
CREATE TABLE IF NOT EXISTS session_turn_transcripts (
    session_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    rendered TEXT NOT NULL,
    PRIMARY KEY(session_id, turn_no),
    FOREIGN KEY(session_id, turn_no)
        REFERENCES session_turns(session_id, turn_no) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS session_messages (
    session_id TEXT NOT NULL
        REFERENCES sessions(session_id) ON DELETE CASCADE,
    turn_no INTEGER NOT NULL,
    msg_index INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'tool')),
    payload_version INTEGER NOT NULL DEFAULT 1,
    byte_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL,
    checksum BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(session_id, msg_index)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS buddy_threads (
    buddy_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id, name_key)
);
CREATE TABLE IF NOT EXISTS buddy_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buddy_id TEXT NOT NULL REFERENCES buddy_threads(buddy_id) ON DELETE CASCADE,
    main_count INTEGER NOT NULL,
    after_turn INTEGER NOT NULL,
    inline_position INTEGER NOT NULL DEFAULT 0,
    model_id TEXT NOT NULL,
    thinking_json TEXT,
    question TEXT,
    reply TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_buddy_turns_thread ON buddy_turns(buddy_id, id);
CREATE TABLE IF NOT EXISTS buddy_messages (
    buddy_id TEXT NOT NULL
        REFERENCES buddy_threads(buddy_id) ON DELETE CASCADE,
    turn_id INTEGER NOT NULL
        REFERENCES buddy_turns(id) ON DELETE CASCADE,
    msg_index INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'tool')),
    payload_version INTEGER NOT NULL DEFAULT 1,
    byte_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL,
    checksum BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(buddy_id, msg_index)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS session_forks (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    source_buddy_id TEXT NOT NULL,
    inherited_turns INTEGER NOT NULL,
    presentations_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_unfinished_turns (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


_CHECKPOINT_DDL = """
CREATE TABLE IF NOT EXISTS session_checkpoints (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    format_version INTEGER NOT NULL,
    covered INTEGER NOT NULL,
    summary_json TEXT NOT NULL,
    digest TEXT NOT NULL
)
"""


_RECOVERY_DDL = """
CREATE TABLE IF NOT EXISTS session_pending_requests (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL
)
"""


def read_schema_version(conn: sqlite3.Connection) -> int:
    """The stored ``schema_version``; 0 when the meta table does not exist yet."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.OperationalError:
        return 0  # a brand-new database: no meta table yet
    return int(row["value"]) if row else 0


def backup_session_db(db_path: Path, version: int, timestamp: str, connect) -> Path:
    """A consistent snapshot next to the database, taken before any migration.

    ``connect`` opens the live database the same way the store does, so the
    backup covers the WAL state too. The copy gets ``0600`` permissions.
    """
    backup_path = db_path.with_suffix(
        db_path.suffix + f".v{version}-backup-{timestamp.replace(':', '')}"
    )
    # The snapshot can contain all messages and credentials in tool output.
    os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(connect()) as source:
        target = sqlite3.connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
    fs.chmod_private(backup_path, 0o600)
    return backup_path


def _too_new(db_path: Path, version: int) -> SnowError:
    return SnowError(
        "session_store_version_too_new",
        f"The built-in agent session store {db_path} uses schema version"
        f" {version}; this build supports up to {SESSION_SCHEMA_VERSION}.",
        next_steps=(
            "Upgrade snow-agent to a build that supports this session store"
            " schema.",
        ),
        details={"stored_version": version, "supported_version": SESSION_SCHEMA_VERSION},
    )


def enable_session_wal(conn: sqlite3.Connection) -> None:
    """Retry only the journal-mode transition, before any application write.

    Simultaneous first connections can both hold read locks while upgrading
    to WAL. SQLite can return BUSY immediately without invoking busy_timeout
    in this case. A new statement observes the winner's persistent WAL mode.
    """
    deadline = time.monotonic() + 30
    delay = 0.005
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            if str(exc) != "database is locked" or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(0.1, delay * 2)


def initialize_session_schema(conn: sqlite3.Connection, db_path: Path) -> None:
    """Create the store on first use; refuse stores written by newer builds.

    Every write path re-checks the version inside its own transaction, so a
    long-lived process cannot silently write an old layout after an external
    upgrade moved the store forward.
    """
    if read_schema_version(conn) == SESSION_SCHEMA_VERSION:
        if conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN"
            " ('meta','sessions','session_turns','session_turn_transcripts',"
            " 'session_messages','session_pending_requests','session_checkpoints',"
            " 'buddy_threads','buddy_turns','buddy_messages','session_forks',"
            " 'session_unfinished_turns')"
        ).fetchone()[0] == 12:
            return
    try:
        _upgrade(conn, db_path)
    except (OSError, sqlite3.Error) as err:
        raise SnowError(
            "session_persist_failed", "Could not initialize the session index and JSONL files.",
            next_steps=("Check configuration directory permissions and available disk space.",),
        ) from err


def _upgrade(conn: sqlite3.Connection, db_path: Path) -> None:
    with indexed_write(conn, db_path.parent) as writer:
        version = read_schema_version(conn)
        if version > SESSION_SCHEMA_VERSION:
            raise _too_new(db_path, version)
        if 0 < version < SESSION_SCHEMA_VERSION:
            backup_session_db(
                db_path, version, datetime.now(timezone.utc).isoformat(),
                lambda: sqlite3.connect(db_path),
            )
        legacy = any(
            row["name"] == "payload_json"
            for row in conn.execute("PRAGMA table_info(session_messages)")
        )
        if legacy:
            conn.execute("ALTER TABLE session_messages RENAME TO legacy_session_messages")
        legacy_buddy = any(
            row["name"] == "messages_json"
            for row in conn.execute("PRAGMA table_info(buddy_turns)")
        )
        if legacy_buddy:
            conn.execute("ALTER TABLE buddy_turns RENAME TO legacy_buddy_turns")
            conn.execute("DROP INDEX IF EXISTS idx_buddy_turns_thread")
        buddy_thread_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(buddy_threads)")
        }
        if buddy_thread_cols and "message_count" not in buddy_thread_cols:
            conn.execute(
                "ALTER TABLE buddy_threads ADD COLUMN message_count INTEGER NOT NULL DEFAULT 0"
            )
        session_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(sessions)")
        }
        if session_cols and "worktree_json" not in session_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN worktree_json TEXT")
        for statement in _SESSION_DDL.strip().rstrip(";").split(";"):
            conn.execute(statement)
        if legacy:
            migrate_messages(conn, writer)
        if legacy_buddy:
            migrate_buddy_messages(conn, writer)
        conn.execute(_RECOVERY_DDL)
        conn.execute(_CHECKPOINT_DDL)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SESSION_SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('seq_counter', '0')"
            " ON CONFLICT(key) DO NOTHING"
        )


def ensure_supported_version(conn: sqlite3.Connection, db_path: Path) -> None:
    """Refuse reads/writes when a newer build upgraded the store behind us."""
    version = read_schema_version(conn)
    if version > SESSION_SCHEMA_VERSION:
        raise _too_new(db_path, version)


def next_seq(conn: sqlite3.Connection) -> int:
    """One monotonic ordering value; deletions never roll it back."""
    row = conn.execute("SELECT value FROM meta WHERE key='seq_counter'").fetchone()
    current = int(row["value"]) if row else 0
    nxt = current + 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('seq_counter', ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(nxt),),
    )
    return nxt
