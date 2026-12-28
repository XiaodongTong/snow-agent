"""SQLite task schema, transactional migrations and backups."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from . import platform_fs as fs
from .errors import SnowError

SCHEMA_VERSION = 6

_V2_TASK_COLUMNS = {
    "queue_seq": "INTEGER",  # enqueue order; resume moves a task to the tail
    "attempt_count": "INTEGER NOT NULL DEFAULT 0",  # failures in this recovery cycle
    "terminal_at": "TEXT",  # when the task first reached completed/cancelled
    "stop_request": "TEXT",  # pending pause/cancel/delete request from a user
}
# Columns added by schema v3 (additive; v2 rows are migrated in place).
_V3_TASK_COLUMNS = {
    "started_at": "TEXT",  # when the task first began executing; never overwritten
    "source_path": "TEXT",  # the caller's plan path string from --file, as typed
}
# Columns added by schema v4 (additive; v3 rows are migrated in place).
_V4_ATTEMPT_COLUMNS = {
    "credential_expires_at": "TEXT",  # non-secret UTC expiry of the round's credential
}
# Columns added by schema v5 (additive; v4 rows are migrated in place).
_V5_TASK_COLUMNS = {
    "title": "TEXT",  # the caller's short task summary; legacy rows stay NULL
}

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    project_key TEXT NOT NULL,
    agent TEXT NOT NULL,
    workflow TEXT NOT NULL,
    input_path TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    stage TEXT NOT NULL,
    session_id TEXT,
    blocked_reason TEXT,
    blocked_detail TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    resume_granted INTEGER NOT NULL DEFAULT 0,
    worker_pid INTEGER,
    worker_started_at TEXT,
    not_before TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    queue_seq INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    terminal_at TEXT,
    started_at TEXT,
    source_path TEXT,
    title TEXT,
    stop_request TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_key, seq);
CREATE INDEX IF NOT EXISTS idx_tasks_queue ON tasks(project_key, queue_seq);
CREATE INDEX IF NOT EXISTS idx_tasks_terminal ON tasks(state, terminal_at);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    agent_pid INTEGER,
    agent_started_at TEXT,
    deadline_at TEXT, -- Historical attempt metadata
    credential_expires_at TEXT,
    report_token_digest TEXT,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, stage, round_no);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    evidence_sha256 TEXT NOT NULL,
    evidence_path TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(task_id, attempt_id, stage)
);
CREATE TABLE IF NOT EXISTS repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    git_dir TEXT NOT NULL,
    common_dir TEXT NOT NULL,
    baseline_head TEXT NOT NULL,
    baseline_branch TEXT,
    ordinal INTEGER NOT NULL,
    UNIQUE(task_id, repo_path)
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_steps_task ON steps(task_id, id);
CREATE TABLE IF NOT EXISTS delivery_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    common_dir TEXT NOT NULL,
    branch TEXT NOT NULL,
    source_path TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    bound_head TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    UNIQUE(task_id, common_dir)
);
CREATE INDEX IF NOT EXISTS idx_delivery_task ON delivery_targets(task_id);
CREATE INDEX IF NOT EXISTS idx_delivery_branch ON delivery_targets(common_dir, branch);
CREATE TABLE IF NOT EXISTS requests (
    key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_tombstones (
    key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def initialize_schema(
    conn: sqlite3.Connection,
    db_path: Path,
    backup: Callable[[int], None],
    ensure_seq_counter: Callable[[sqlite3.Connection], None],
) -> None:
    """Create or migrate the store; old rows stay readable throughout."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.OperationalError:
        row = None  # a brand-new database: no meta table yet
    version = int(row["value"]) if row else 0
    if version > SCHEMA_VERSION:
        raise SnowError(
            "task_store_version_too_new",
            f"The task store {db_path} uses schema version {version};"
            f" this build supports up to {SCHEMA_VERSION}.",
            next_steps=("Run snow-agent from a build that supports this task store schema.",),
        )
    if version in (1, 2, 3, 4, 5):
        # Migrate before the shared DDL: the v2 indexes reference the
        # columns the migration adds. One consistent backup covers the
        # whole chain; every intermediate version stays readable.
        backup(version)
        if version == 1:
            _migrate_v2(conn)
        if version in (1, 2):
            _migrate_v3(conn)
        if version in (1, 2, 3):
            _migrate_v4(conn)
        if version in (1, 2, 3, 4):
            _migrate_v5(conn)
        _migrate_v6(conn)
    conn.executescript(_DDL)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if row is None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
        ensure_seq_counter(conn)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """One transactional v1 -> v2 migration."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for column, decl in _V2_TASK_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {decl}")
        # One-time compatibility backfill: enqueue order mirrors history
        # order, and legacy terminal tasks keep their last update time as
        # the terminal time (never refreshed afterwards).
        conn.execute("UPDATE tasks SET queue_seq = seq WHERE queue_seq IS NULL")
        conn.execute(
            "UPDATE tasks SET terminal_at = updated_at WHERE terminal_at IS NULL"
            " AND state IN ('completed','cancelled')"
        )
        conn.execute(
            "UPDATE tasks SET stop_request = 'cancel'"
            " WHERE stop_request IS NULL AND cancel_requested = 1"
        )
        _bump_schema_version(conn, 2)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """One transactional v2 -> v3 migration (also runs after v1 -> v2)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for column, decl in _V3_TASK_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {decl}")
        # One-time compatibility backfill: the first attempt row is the
        # trusted record that a legacy task began executing. Tasks that
        # never started an attempt (still queued, cancelled before start)
        # keep NULL and stay a placeholder in the views.
        conn.execute(
            "UPDATE tasks SET started_at = ("
            " SELECT MIN(created_at) FROM attempts WHERE attempts.task_id = tasks.task_id)"
            " WHERE started_at IS NULL"
        )
        _bump_schema_version(conn, 3)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """One transactional v3 -> v4 migration (additive attempt metadata)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(attempts)").fetchall()}
        for column, decl in _V4_ATTEMPT_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE attempts ADD COLUMN {column} {decl}")
        _bump_schema_version(conn, 4)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """One transactional v4 -> v5 migration (additive task title column)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for column, decl in _V5_TASK_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {decl}")
        _bump_schema_version(conn, 5)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """One transactional v5 -> v6 migration.

    Delivery targets live in their own table, created by the shared DDL after
    this bump. Existing tasks keep zero rows until an explicit target is bound.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _bump_schema_version(conn, SCHEMA_VERSION)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _bump_schema_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(version),),
    )


def backup_before_migration(db_path: Path, version: int, timestamp: str, connect: Callable) -> None:
    """A consistent SQLite snapshot next to the database, before any DDL."""
    backup_path = db_path.with_suffix(
        db_path.suffix + f".v{version}-backup-{timestamp.replace(':', '')}"
    )
    with connect() as source:
        target = sqlite3.connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
    fs.chmod_private(backup_path, 0o600)


def read_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return int(row["value"]) if row else 0
