"""Persistent delegation task store (SQLite).

The store owns ``tasks.sqlite3`` plus the per-task data directories under
``tasks/<task_id>/`` inside the snow-agent config directory. It provides
transactional access only: business rules (state transitions, queueing,
evidence checks) live in :mod:`snow_agent.core.delegation` and the worker.
All timestamps are UTC ISO-8601 strings; unknown future schema versions are
refused, never migrated.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import CONFIG_DIR_ENV
from .errors import SnowError

SCHEMA_VERSION = 5
DB_FILENAME = "tasks.sqlite3"
TASKS_DIRNAME = "tasks"
LOCKS_DIRNAME = "locks"
LOGS_DIRNAME = "logs"

TASK_STATES = (
    "queued", "running", "paused", "blocked", "unknown", "completed", "cancelled",
)
STAGES = ("preflight", "implement", "commit", "finalize")
REPORT_STAGES = ("implemented", "committed")
# The one queue-right rule: exactly these states hold the project FIFO slot.
ACTIVE_STATES = ("queued", "running", "blocked", "unknown")
QUEUE_HOLDING_STATES = ACTIVE_STATES
TERMINAL_STATES = ("completed", "cancelled")
STOP_ACTIONS = ("pause", "cancel", "delete")
# Columns added by schema v2 (additive; v1 rows are migrated in place).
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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_from_timestamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_task_id() -> str:
    return "t-" + secrets.token_hex(8)


def new_attempt_id() -> str:
    return "a-" + secrets.token_hex(8)


def new_receipt_id() -> str:
    return "r-" + secrets.token_hex(8)


def new_request_id() -> str:
    return "req-" + secrets.token_hex(12)


def device_id(base_dir: Path) -> str:
    """Stable per-device identity kept next to the task store."""
    path = base_dir / "device_id"
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = "dev-" + secrets.token_hex(10)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")
    return value


class TaskStore:
    """Transactional access to the delegation task database and task dirs."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        elif os.environ.get(CONFIG_DIR_ENV):
            self.base_dir = Path(os.environ[CONFIG_DIR_ENV])
        else:
            self.base_dir = Path.home() / ".snow-agent"
        self.db_path = self.base_dir / DB_FILENAME
        self.tasks_root = self.base_dir / TASKS_DIRNAME
        self.locks_dir = self.base_dir / LOCKS_DIRNAME
        self.logs_dir = self.base_dir / LOGS_DIRNAME

    # ---- layout and connections -------------------------------------------

    def ensure_layout(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.base_dir, 0o700)
        for sub in (self.tasks_root, self.locks_dir, self.logs_dir):
            sub.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(sub, 0o700)

    def task_dir(self, task_id: str) -> Path:
        return self.tasks_root / task_id

    def products_dir(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "products"

    def evidence_dir(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "evidence"

    def socket_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "task.sock"

    def create_task_layout(self, task_id: str) -> Path:
        """Create the protected per-task directories and return the task dir."""
        root = self.task_dir(task_id)
        for sub in (root, self.products_dir(task_id), self.evidence_dir(task_id)):
            sub.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(sub, 0o700)
        return root

    @contextmanager
    def connect(self):
        """Open the database; ``BEGIN IMMEDIATE`` keeps writers serialized."""
        self.ensure_layout()
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    def init(self) -> None:
        """Create or migrate the store; old rows stay readable throughout."""
        self.ensure_layout()
        with self.connect() as conn:
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
            except sqlite3.OperationalError:
                row = None  # a brand-new database: no meta table yet
            version = int(row["value"]) if row else 0
            if version > SCHEMA_VERSION:
                raise SnowError(
                    "task_store_version_too_new",
                    f"The task store {self.db_path} uses schema version {version};"
                    f" this build supports up to {SCHEMA_VERSION}.",
                    next_steps=(
                        "Run snow-agent from a build that supports this task store schema.",
                    ),
                )
            if version in (1, 2, 3, 4):
                # Migrate before the shared DDL: the v2 indexes reference the
                # columns the migration adds. One consistent backup covers the
                # whole chain; every intermediate version stays readable.
                self._backup_before_migration(version)
                if version == 1:
                    self._migrate_v2(conn)
                if version in (1, 2):
                    self._migrate_v3(conn)
                if version in (1, 2, 3):
                    self._migrate_v4(conn)
                self._migrate_v5(conn)
            conn.executescript(_DDL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                if row is None:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
                self._ensure_seq_counter(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _migrate_v2(self, conn: sqlite3.Connection) -> None:
        """One transactional v1 -> v2 migration."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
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
            self._bump_schema_version(conn, 2)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _migrate_v3(self, conn: sqlite3.Connection) -> None:
        """One transactional v2 -> v3 migration (also runs after v1 -> v2)."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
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
            self._bump_schema_version(conn, 3)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _migrate_v4(self, conn: sqlite3.Connection) -> None:
        """One transactional v3 -> v4 migration (additive attempt metadata)."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                row["name"] for row in conn.execute("PRAGMA table_info(attempts)").fetchall()
            }
            for column, decl in _V4_ATTEMPT_COLUMNS.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE attempts ADD COLUMN {column} {decl}")
            self._bump_schema_version(conn, 4)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _migrate_v5(self, conn: sqlite3.Connection) -> None:
        """One transactional v4 -> v5 migration (additive task title column)."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            for column, decl in _V5_TASK_COLUMNS.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {decl}")
            self._bump_schema_version(conn, SCHEMA_VERSION)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _bump_schema_version(conn: sqlite3.Connection, version: int) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(version),),
        )

    def _backup_before_migration(self, version: int) -> None:
        """A consistent SQLite snapshot next to the database, before any DDL."""
        backup_path = self.db_path.with_suffix(
            self.db_path.suffix + f".v{version}-backup-{now_iso().replace(':', '')}"
        )
        with self.connect() as source:
            target = sqlite3.connect(backup_path)
            try:
                source.backup(target)
            finally:
                target.close()
        os.chmod(backup_path, 0o600)

    def _archive_index_max_seq(self) -> int:
        """The highest seq already archived under logs/tasks (0 when none)."""
        index_path = self.logs_dir / "tasks" / "index.jsonl"
        try:
            lines = index_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        highest = 0
        for line in lines:
            try:
                value = int(json.loads(line).get("seq") or 0)
            except (ValueError, json.JSONDecodeError):
                continue
            highest = max(highest, value)
        return highest

    def _ensure_seq_counter(self, conn: sqlite3.Connection) -> None:
        """One persistent monotonic counter for seq/enqueue order.

        Initialized once from the hottest value in the hot table, the archived
        index and any existing counter; afterwards it only grows, so deleting
        or archiving every hot row never reuses a seq.
        """
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS top FROM tasks").fetchone()
        floor = max(int(row["top"]), self._archive_index_max_seq())
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('seq_counter', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=MAX(value, excluded.value)",
            (str(floor),),
        )

    def _next_counter(self, conn: sqlite3.Connection) -> int:
        self._ensure_seq_counter(conn)
        row = conn.execute("SELECT value FROM meta WHERE key='seq_counter'").fetchone()
        nxt = int(row["value"]) + 1
        conn.execute(
            "UPDATE meta SET value=? WHERE key='seq_counter'", (str(nxt),)
        )
        return nxt

    def _read_schema_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else 0

    # ---- tasks -------------------------------------------------------------

    def create_task(
        self,
        *,
        project_key: str,
        agent: str,
        workflow: str,
        input_path: str,
        input_sha256: str,
        idempotency_key: str,
        fingerprint: str,
        source_path: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Insert a queued task; the idempotency key deduplicates submissions.

        Same key + same fingerprint returns the original task; a different
        fingerprint raises ``idempotency_conflict``. ``source_path`` keeps the
        caller's plan path string from ``--file`` exactly as typed; inline
        ``--task`` submissions leave it NULL. ``title`` is the caller's short
        summary and stays NULL for untitled (legacy) submissions.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._read_schema_version(conn) != SCHEMA_VERSION:
                    self._refuse_version(conn)
                existing = conn.execute(
                    "SELECT task_id, fingerprint FROM requests WHERE key=?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    if existing["fingerprint"] != fingerprint:
                        raise SnowError(  # the except clause rolls the read-only txn back
                            "idempotency_conflict",
                            f"The idempotency key {idempotency_key!r} was already used"
                            " with a different request.",
                            next_steps=(
                                "Keep one key per logical submission, or reuse the exact"
                                " same input to retrieve the original task.",
                            ),
                        )
                    conn.execute("COMMIT")
                    return self.get_task(existing["task_id"])
                task_id = new_task_id()
                now = now_iso()
                seq = self._next_counter(conn)
                conn.execute(
                    "INSERT INTO tasks(task_id, seq, queue_seq, project_key, agent, workflow,"
                    " input_path, input_sha256, source_path, title, state, stage,"
                    " created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,'queued','preflight',?,?)",
                    (
                        task_id,
                        seq,
                        seq,
                        project_key,
                        agent,
                        workflow,
                        input_path,
                        input_sha256,
                        source_path,
                        title,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO requests(key, fingerprint, task_id, created_at)"
                    " VALUES(?,?,?,?)",
                    (idempotency_key, fingerprint, task_id, now),
                )
                conn.execute("COMMIT")
                return self.get_task(task_id)
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _refuse_version(conn: sqlite3.Connection) -> None:
        conn.execute("ROLLBACK")
        raise SnowError(
            "task_store_version_too_new",
            "The task store uses an unknown schema version.",
            next_steps=("Run snow-agent from a build that supports this task store schema.",),
        )

    def _task_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        task = dict(row)
        task["cancel_requested"] = bool(task["cancel_requested"])
        task["resume_granted"] = bool(task["resume_granted"])
        if task.get("queue_seq") is None:
            task["queue_seq"] = task["seq"]
        return task

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise SnowError(
                "task_not_found",
                f"Task {task_id!r} does not exist.",
                next_steps=("Run 'snow-agent task list' to see known tasks.",),
            )
        return self._task_from_row(row)

    def find_task(self, task_id: str) -> dict[str, Any] | None:
        try:
            return self.get_task(task_id)
        except SnowError:
            return None

    def list_tasks(self, project_key: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM tasks"
        params: tuple[Any, ...] = ()
        if project_key is not None:
            query += " WHERE project_key=?"
            params = (project_key,)
        query += " ORDER BY seq"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._task_from_row(row) for row in rows]

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields = dict(fields, updated_at=now_iso())
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"UPDATE tasks SET {assignments} WHERE task_id=?",
                    (*fields.values(), task_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def claim_task(self, task_id: str, worker_pid: int, worker_started_at: str) -> bool:
        """Compare-and-update queued -> running; only one claimant wins.

        The claim also re-checks the project FIFO right inside the same
        transaction: a queued task never starts while an earlier task of the
        same project holds the queue (queued/running/blocked/unknown in
        enqueue order). Paused and terminal tasks never hold the queue.
        ``started_at`` records the first claim only: retries, pauses, resumes
        and worker restarts claim again without refreshing it.
        """
        holders = ",".join(f"'{state}'" for state in QUEUE_HOLDING_STATES)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE tasks SET state='running', worker_pid=?, worker_started_at=?,"
                    " started_at=COALESCE(started_at, ?),"
                    " not_before=NULL, updated_at=? WHERE task_id=? AND state='queued'"
                    " AND (not_before IS NULL OR not_before <= ?)"
                    " AND NOT EXISTS (SELECT 1 FROM tasks t2 WHERE"
                    " t2.project_key = tasks.project_key AND t2.queue_seq < tasks.queue_seq"
                    f" AND t2.state IN ({holders}))",
                    (worker_pid, worker_started_at, now_iso(), now_iso(), task_id, now_iso()),
                )
                claimed = cur.rowcount == 1
                conn.execute("COMMIT")
                return claimed
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def transition_queued_task(self, task_id: str, state: str) -> bool:
        """Compare-and-update queued -> ``state``; loses only to a live claim.

        Used by pause/cancel of not-yet-running tasks; the caller has already
        confirmed there is nothing to stop or roll back.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                fields = {
                    "state": state,
                    "worker_pid": None,
                    "worker_started_at": None,
                    "not_before": None,
                    "stop_request": None,
                    "cancel_requested": 0,
                    "updated_at": now_iso(),
                }
                if state in TERMINAL_STATES:
                    fields["terminal_at"] = now_iso()
                assignments = ", ".join(f"{name}=?" for name in fields)
                cur = conn.execute(
                    f"UPDATE tasks SET {assignments} WHERE task_id=? AND state='queued'",
                    (*fields.values(), task_id),
                )
                done = cur.rowcount == 1
                conn.execute("COMMIT")
                return done
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def cancel_queued_task(self, task_id: str) -> bool:
        """Compare-and-update queued -> cancelled; loses only to a live claim."""
        return self.transition_queued_task(task_id, "cancelled")

    def delete_request(self, key: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM requests WHERE key=?", (key,))

    def requeue_task(
        self,
        task_id: str,
        *,
        stage: str | None = None,
        delay_s: float = 0.0,
        tail: bool = False,
    ) -> None:
        """Return a claimed task to the queue (optionally after a delay).

        ``tail=True`` assigns a fresh enqueue order so the task lines up behind
        every task currently waiting in its project (used by user resume).
        """
        not_before = utc_from_timestamp(datetime.now(timezone.utc).timestamp() + delay_s)
        fields: dict[str, Any] = {
            "state": "queued",
            "worker_pid": None,
            "worker_started_at": None,
            "not_before": not_before,
        }
        if stage is not None:
            fields["stage"] = stage
        if tail:
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT state FROM tasks WHERE task_id=?", (task_id,)
                    ).fetchone()
                    if row is not None:
                        fields["queue_seq"] = self._next_counter(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self.update_task(task_id, **fields)

    def record_attempt_failure(
        self,
        task_id: str,
        reason: str,
        detail: dict[str, Any] | None,
        *,
        max_attempts: int,
        retry_delays: tuple[float, ...],
    ) -> dict[str, Any]:
        """Atomically record one failed execution against the retry budget.

        Counts only while the task is queued or running (the states a worker
        can be executing in), so daemon restarts, repeated verification and
        re-entry never double-count. Returns the verdict:
        ``{"action": "retry"|"paused", "attempt_count": n, "not_before"?: str}``.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT state, attempt_count FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone()
                if row is None or row["state"] not in ("queued", "running"):
                    conn.execute("COMMIT")
                    return {"action": "noop", "attempt_count": row["attempt_count"] if row else 0}
                count = int(row["attempt_count"] or 0) + 1
                now = now_iso()
                if count >= max_attempts:
                    conn.execute(
                        "UPDATE tasks SET state='paused', attempt_count=?,"
                        " blocked_reason=?, blocked_detail=?, worker_pid=NULL,"
                        " worker_started_at=NULL, not_before=NULL, updated_at=?"
                        " WHERE task_id=?",
                        (
                            count,
                            reason,
                            json.dumps(
                                {**(detail or {}), "attempts": count}, ensure_ascii=False
                            ),
                            now,
                            task_id,
                        ),
                    )
                    conn.execute("COMMIT")
                    return {"action": "paused", "attempt_count": count}
                delay = retry_delays[min(count - 1, len(retry_delays) - 1)]
                not_before = utc_from_timestamp(
                    datetime.now(timezone.utc).timestamp() + delay
                )
                conn.execute(
                    "UPDATE tasks SET state='queued', attempt_count=?,"
                    " blocked_reason=NULL, blocked_detail=NULL, worker_pid=NULL,"
                    " worker_started_at=NULL, not_before=?, updated_at=? WHERE task_id=?",
                    (count, not_before, now, task_id),
                )
                conn.execute("COMMIT")
                return {
                    "action": "retry",
                    "attempt_count": count,
                    "not_before": not_before,
                    "delay_s": delay,
                }
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def reset_attempt_budget(self, task_id: str) -> None:
        """Open a new recovery cycle (stage progress or user resume)."""
        self.update_task(task_id, attempt_count=0)

    def set_stage(self, task_id: str, stage: str) -> None:
        # Forward stage progress opens a fresh per-stage retry budget.
        self.update_task(
            task_id,
            stage=stage,
            blocked_reason=None,
            blocked_detail=None,
            attempt_count=0,
        )

    def set_blocked(self, task_id: str, reason: str, detail: dict[str, Any] | None = None) -> None:
        self.update_task(
            task_id,
            state="blocked",
            blocked_reason=reason,
            blocked_detail=json.dumps(detail or {}, ensure_ascii=False),
        )

    def set_paused(self, task_id: str, reason: str, detail: dict[str, Any] | None = None) -> None:
        self.update_task(
            task_id,
            state="paused",
            blocked_reason=reason,
            blocked_detail=json.dumps(detail or {}, ensure_ascii=False),
            worker_pid=None,
            worker_started_at=None,
            not_before=None,
            stop_request=None,
            cancel_requested=0,
        )

    def mark_terminal(self, task_id: str, state: str) -> None:
        """Enter completed/cancelled; ``terminal_at`` is set once, never refreshed."""
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE tasks SET state=?, terminal_at=COALESCE(terminal_at, ?),"
                    " blocked_reason=NULL, blocked_detail=NULL, worker_pid=NULL,"
                    " worker_started_at=NULL, not_before=NULL, stop_request=NULL,"
                    " cancel_requested=0, updated_at=? WHERE task_id=?",
                    (state, now, now, task_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # ---- stop requests --------------------------------------------------------

    def request_stop(self, task_id: str, action: str) -> None:
        """Persist a pause/cancel/delete request; a live worker finishes it."""
        fields: dict[str, Any] = {"stop_request": action, "updated_at": now_iso()}
        if action == "cancel":
            fields["cancel_requested"] = 1
        self.update_task(task_id, **fields)

    def clear_stop(self, task_id: str, **fields: Any) -> None:
        base: dict[str, Any] = {"stop_request": None, "cancel_requested": 0}
        self.update_task(task_id, **{**base, **fields})

    # ---- deletion and tombstones ----------------------------------------------

    def remove_task_rows(self, task_id: str, *, tombstone_request: bool = True) -> None:
        """Delete every hot row of one task in one transaction.

        With ``tombstone_request`` the idempotency request becomes a minimal
        tombstone (key + fingerprint only, no plan or evidence): resubmitting
        the same key returns ``task_deleted`` instead of executing again.
        Without it (archiving) the request is answered from the archive index.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                request = conn.execute(
                    "SELECT key, fingerprint FROM requests WHERE task_id=?", (task_id,)
                ).fetchone()
                if request is not None:
                    if tombstone_request:
                        conn.execute(
                            "INSERT INTO request_tombstones(key, fingerprint, task_id,"
                            " created_at) VALUES(?,?,?,?)"
                            " ON CONFLICT(key) DO NOTHING",
                            (request["key"], request["fingerprint"], task_id, now_iso()),
                        )
                    conn.execute("DELETE FROM requests WHERE key=?", (request["key"],))
                for table in ("reports", "attempts", "repos", "steps", "tasks"):
                    conn.execute(f"DELETE FROM {table} WHERE task_id=?", (task_id,))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def remove_task_dir(self, task_id: str) -> None:
        import shutil

        shutil.rmtree(self.task_dir(task_id), ignore_errors=True)

    def tombstone_for_key(self, key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM request_tombstones WHERE key=?", (key,)
            ).fetchone()
        return dict(row) if row else None

    def set_unknown(self, task_id: str, reason: str, detail: dict[str, Any] | None = None) -> None:
        self.update_task(
            task_id,
            state="unknown",
            blocked_reason=reason,
            blocked_detail=json.dumps(detail or {}, ensure_ascii=False),
        )

    # ---- attempts ----------------------------------------------------------

    def create_attempt(
        self,
        task_id: str,
        stage: str,
        kind: str,
        *,
        report_token_digest: str | None = None,
    ) -> dict[str, Any]:
        attempt_id = new_attempt_id()
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(round_no), 0) + 1 AS next FROM attempts"
                    " WHERE task_id=? AND stage=?",
                    (task_id, stage),
                ).fetchone()
                conn.execute(
                    "INSERT INTO attempts(attempt_id, task_id, stage, round_no, kind,"
                    " report_token_digest, state, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        attempt_id,
                        task_id,
                        stage,
                        row["next"],
                        kind,
                        report_token_digest,
                        "active",
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self.get_attempt(attempt_id)

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
        if row is None:
            raise SnowError("stale_attempt", f"Attempt {attempt_id!r} does not exist.")
        return dict(row)

    def attempts_for(self, task_id: str, stage: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM attempts WHERE task_id=?"
        params: list[Any] = [task_id]
        if stage is not None:
            query += " AND stage=?"
            params.append(stage)
        query += " ORDER BY round_no"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def active_attempt(self, task_id: str, stage: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND stage=? AND state='active'"
                " ORDER BY round_no DESC LIMIT 1",
                (task_id, stage),
            ).fetchone()
        return dict(row) if row else None

    def update_attempt(self, attempt_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields = dict(fields, updated_at=now_iso())
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE attempts SET {assignments} WHERE attempt_id=?",
                (*fields.values(), attempt_id),
            )

    def finish_attempt(self, attempt_id: str, state: str) -> None:
        self.update_attempt(attempt_id, state=state)

    def missing_report_count(self, task_id: str, stage: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM attempts WHERE task_id=? AND stage=?"
                " AND kind='missing_report'",
                (task_id, stage),
            ).fetchone()
        return int(row["n"])

    def consecutive_missing_reports(self, task_id: str, stage: str) -> int:
        """Automatic missing-report rounds since the last authorized round.

        A user-authorized round (start/resume) resets the automatic
        budget without erasing the persisted history.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT kind FROM attempts WHERE task_id=? AND stage=?"
                " ORDER BY round_no DESC",
                (task_id, stage),
            ).fetchall()
        count = 0
        for row in rows:
            if row["kind"] == "missing_report":
                count += 1
            else:
                break
        return count

    # ---- reports -----------------------------------------------------------

    def record_report(
        self,
        *,
        task_id: str,
        attempt_id: str,
        stage: str,
        evidence_sha256: str,
        evidence_path: str,
    ) -> tuple[dict[str, Any], bool]:
        """Persist a stage report; idempotent per task/attempt/stage.

        Returns ``(report, created)``; a duplicate with the same fingerprint
        returns the original receipt, a different fingerprint raises
        ``report_conflict``.
        """
        receipt_id = new_receipt_id()
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM reports WHERE task_id=? AND attempt_id=? AND stage=?",
                    (task_id, attempt_id, stage),
                ).fetchone()
                if existing is not None:
                    if existing["evidence_sha256"] != evidence_sha256:
                        raise SnowError(  # the except clause rolls the read-only txn back
                            "report_conflict",
                            f"A different {stage} report for this attempt already exists.",
                            next_steps=(
                                "Reuse the original evidence file; conflicting evidence"
                                " requires a new execution round.",
                            ),
                        )
                    conn.execute("COMMIT")
                    return dict(existing), False
                conn.execute(
                    "INSERT INTO reports(task_id, attempt_id, stage, evidence_sha256,"
                    " evidence_path, receipt_id, created_at) VALUES(?,?,?,?,?,?,?)",
                    (task_id, attempt_id, stage, evidence_sha256, evidence_path, receipt_id, now),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self.report_for(task_id, attempt_id, stage), True

    def report_for(self, task_id: str, attempt_id: str, stage: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM reports WHERE task_id=? AND attempt_id=? AND stage=?",
                (task_id, attempt_id, stage),
            ).fetchone()
        return dict(row) if row else None

    def latest_report(self, task_id: str, stage: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM reports WHERE task_id=? AND stage=? ORDER BY id DESC LIMIT 1",
                (task_id, stage),
            ).fetchone()
        return dict(row) if row else None

    # ---- repos, steps ------------------------------------------------------

    def freeze_repos(self, task_id: str, repos: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM repos WHERE task_id=?", (task_id,))
                for ordinal, repo in enumerate(repos):
                    conn.execute(
                        "INSERT INTO repos(task_id, repo_path, git_dir, common_dir,"
                        " baseline_head, baseline_branch, ordinal) VALUES(?,?,?,?,?,?,?)",
                        (
                            task_id,
                            repo["repo_path"],
                            repo["git_dir"],
                            repo["common_dir"],
                            repo["baseline_head"],
                            repo["baseline_branch"],
                            ordinal,
                        ),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def repos_for(self, task_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM repos WHERE task_id=? ORDER BY ordinal", (task_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def add_step(
        self, task_id: str, stage: str, kind: str, detail: dict[str, Any]
    ) -> dict[str, Any]:
        now = now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO steps(task_id, stage, kind, detail, created_at) VALUES(?,?,?,?,?)",
                (task_id, stage, kind, json.dumps(detail, ensure_ascii=False), now),
            )
            step_id = cur.lastrowid
        return {"id": step_id, "task_id": task_id, "stage": stage, "kind": kind, "created_at": now}

    def steps_for(
        self, task_id: str, kind: str | None = None, stage: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM steps WHERE task_id=?"
        params: list[Any] = [task_id]
        if kind is not None:
            query += " AND kind=?"
            params.append(kind)
        if stage is not None:
            query += " AND stage=?"
            params.append(stage)
        query += " ORDER BY id"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        steps = []
        for row in rows:
            step = dict(row)
            step["detail"] = json.loads(step["detail"])
            steps.append(step)
        return steps

    def latest_step(
        self, task_id: str, kind: str, stage: str | None = None
    ) -> dict[str, Any] | None:
        steps = self.steps_for(task_id, kind=kind, stage=stage)
        return steps[-1] if steps else None

    # ---- queue queries -----------------------------------------------------

    def project_active_tasks(self, project_key: str) -> list[dict[str, Any]]:
        holders = ",".join(f"'{state}'" for state in QUEUE_HOLDING_STATES)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks WHERE project_key=? AND state IN ({holders})"
                " ORDER BY queue_seq",
                (project_key,),
            ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def running_tasks(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE state='running' ORDER BY queue_seq"
            ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def blocked_tasks(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE state='blocked' ORDER BY queue_seq"
            ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def review_tasks(self) -> list[dict[str, Any]]:
        """Blocked and unknown tasks the recovery loop must re-verify."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE state IN ('blocked','unknown')"
                " ORDER BY queue_seq"
            ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def queued_tasks(self, *, due_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM tasks WHERE state='queued'"
        if due_only:
            query += " AND (not_before IS NULL OR not_before <= ?)"
        query += " ORDER BY queue_seq"
        params: tuple[Any, ...] = (now_iso(),) if due_only else ()
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._task_from_row(row) for row in rows]

    def state_counts(self) -> dict[str, int]:
        """Aggregate counts for the whole hot store (one SQL pass)."""
        counts = dict.fromkeys(TASK_STATES, 0)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM tasks GROUP BY state"
            ).fetchall()
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + int(row["n"])
        return counts

    def max_seq(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS top FROM tasks").fetchone()
        return int(row["top"])

    # ---- pagination (SQL keyset; never full-table slices) ---------------------

    def page_tasks(
        self,
        *,
        project_key: str | None = None,
        limit: int,
        top_seq: int | None = None,
        last_seq: int | None = None,
        states: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """At most ``limit + 1`` tasks (one page plus a lookahead row).

        Newest seq first, strictly below the cursor bounds; never loads the
        whole table.
        """
        params: list[Any] = []
        query = "SELECT * FROM tasks"
        conditions: list[str] = []
        if top_seq is not None:
            conditions.append("seq <= ?")
            params.append(top_seq)
        if last_seq is not None:
            conditions.append("seq < ?")
            params.append(last_seq)
        if project_key is not None:
            conditions.append("project_key=?")
            params.append(project_key)
        if states is not None:
            holders = ",".join(f"'{state}'" for state in states)
            conditions.append(f"state IN ({holders})")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY seq DESC LIMIT ?"
        params.append(limit + 1)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._task_from_row(row) for row in rows]

    def page_queue_tasks(
        self,
        *,
        project_key: str | None = None,
        limit: int,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """At most ``limit + 1`` non-terminal tasks in execution order.

        Slot-holding states (queued/running/blocked/unknown) line up by
        queue_seq, whoever runs first listed first; paused tasks line up
        after them because resuming re-enqueues at the project tail. The
        queue is live, so pages walk by position, not by a keyset bound.
        """
        params: list[Any] = []
        query = (
            "SELECT * FROM tasks WHERE state IN"
            " ('queued','running','blocked','unknown','paused')"
        )
        conditions: list[str] = []
        if project_key is not None:
            conditions.append("project_key=?")
            params.append(project_key)
        if conditions:
            query += " AND " + " AND ".join(conditions)
        query += " ORDER BY (state='paused'), queue_seq, seq LIMIT ? OFFSET ?"
        params.extend((limit + 1, offset))
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._task_from_row(row) for row in rows]

    # ---- history retention candidates ------------------------------------------

    def terminal_overflow(self, retain: int) -> list[dict[str, Any]]:
        """Terminal tasks beyond the newest ``retain``, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE state IN ('completed','cancelled')"
                " ORDER BY COALESCE(terminal_at, updated_at) DESC, seq DESC"
                " LIMIT -1 OFFSET ?",
                (retain,),
            ).fetchall()
        overflow = [self._task_from_row(row) for row in rows]
        overflow.reverse()  # archive the oldest first
        return overflow

    def terminal_count(self) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE state IN ('completed','cancelled')"
            ).fetchone()
        return int(row["n"])

    def running_repo_paths(self) -> list[list[str]]:
        """Frozen repo paths of tasks currently running (other projects)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT r.common_dir FROM repos r JOIN tasks t"
                " ON t.task_id = r.task_id WHERE t.state='running'"
            ).fetchall()
        return [row["common_dir"] for row in rows]

    def request_for_key(self, key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM requests WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None
