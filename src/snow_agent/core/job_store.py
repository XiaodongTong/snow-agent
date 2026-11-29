"""SQLite store for automation jobs and their run history.

Jobs live in a dedicated ``jobs.sqlite3`` beside the other stores —
deliberately not inside ``config.json`` (whose strict three-key shape is a
tested contract) nor ``tasks.sqlite3`` (the delegation queue's write lock).
WAL mode and a busy timeout keep concurrent daemon ticks and CLI writes
safe. Every public method is transactional; run history is pruned per job
to a bounded window.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path
from typing import Any

from .config import ensure_state_layout
from .errors import SnowError
from .util import process_alive

DB_FILENAME = "jobs.sqlite3"
SCHEMA_VERSION = 1
RUNS_KEEP = 100
BUSY_TIMEOUT_MS = 5000

RUN_STATES = (
    "running",
    "completed",
    "filtered",
    "failed",
    "timed_out",
    "job_runner_died",
    "cancelled",
)

OVERLAP_POLICIES = ("skip", "allow")


def _now_iso() -> str:
    return datetime.now(dt_timezone.utc).isoformat(timespec="seconds")


def _job_not_found(name: str) -> SnowError:
    return SnowError(
        "job_not_found",
        f"Job {name!r} is not defined.",
        next_steps=("Run 'snow-agent job list' to see the configured jobs.",),
    )


class JobStore:
    """Transactional CRUD for job definitions and run history."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        from .config import resolve_config_dir

        self.base_dir = resolve_config_dir(base_dir)
        self.db_path = self.base_dir / DB_FILENAME

    # ---- schema ---------------------------------------------------------------

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            conn = sqlite3.connect(
                f"file:{self.db_path.resolve()}?mode=ro",
                uri=True,
                timeout=BUSY_TIMEOUT_MS / 1000,
            )
        else:
            conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_MS / 1000)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        ensure_state_layout(self.base_dir)
        with self._connect() as conn:
            version = 0
            if self._has_meta(conn):
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                version = int(row["value"]) if row else 0
            if version > SCHEMA_VERSION:
                raise SnowError(
                    "job_store_version_too_new",
                    f"The job store {self.db_path} uses schema version {version};"
                    " this build supports up to"
                    f" {SCHEMA_VERSION}. Writing would break the file, so the"
                    " operation was refused.",
                    next_steps=(
                        "Run snow-agent from a build that supports this schema.",
                    ),
                )
            if version and version < SCHEMA_VERSION:
                raise SnowError(
                    "job_store_corrupt",
                    f"The job store {self.db_path} uses unknown schema version {version}.",
                    next_steps=("Inspect or rebuild the file with 'snow-agent job list'.",),
                )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS jobs(
                    name TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    schedule_kind TEXT NOT NULL,
                    schedule_expr TEXT NOT NULL,
                    timezone TEXT,
                    collector_json TEXT NOT NULL,
                    filter_json TEXT NOT NULL,
                    action_json TEXT NOT NULL,
                    overlap_policy TEXT NOT NULL DEFAULT 'skip',
                    next_run_at TEXT,
                    last_run_at TEXT,
                    last_status TEXT,
                    active_run_id TEXT,
                    active_pid INTEGER,
                    active_started_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS job_runs(
                    run_id TEXT PRIMARY KEY,
                    job_name TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    state TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    worker_pid INTEGER,
                    worker_started_at TEXT,
                    collector_exit_code INTEGER,
                    collector_summary TEXT,
                    filter_matched INTEGER,
                    filter_reason TEXT,
                    action_kind TEXT,
                    action_result_json TEXT,
                    error_code TEXT,
                    error_message TEXT
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(enabled, next_run_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_runs_job"
                " ON job_runs(job_name, started_at DESC)"
            )

    @staticmethod
    def _has_meta(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute("SELECT 1 FROM meta LIMIT 1")
            return True
        except sqlite3.OperationalError:
            return False

    def _readable(self) -> bool:
        """Whether the store file exists with its tables (read paths only)."""
        if not self.db_path.is_file():
            return False
        try:
            conn = self._connect(read_only=True)
        except sqlite3.Error:
            return False
        try:
            conn.execute("SELECT 1 FROM jobs LIMIT 1")
        except sqlite3.Error:
            return False
        finally:
            conn.close()
        return True

    def _check_version_readonly(self) -> None:
        """Read paths refuse a store written by a newer build (no writes)."""
        if not self.db_path.is_file():
            return
        conn = self._connect(read_only=True)
        try:
            if not self._has_meta(conn):
                return
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
        except sqlite3.Error:
            return
        finally:
            conn.close()
        version = int(row["value"]) if row else 0
        if version > SCHEMA_VERSION:
            raise SnowError(
                "job_store_version_too_new",
                f"The job store {self.db_path} uses schema version {version};"
                f" this build supports up to {SCHEMA_VERSION}.",
                next_steps=(
                    "Run snow-agent from a build that supports this schema.",
                ),
            )

    # ---- job definitions --------------------------------------------------------

    def add_job(
        self,
        *,
        name: str,
        enabled: bool,
        schedule_kind: str,
        schedule_expr: str,
        timezone: str | None,
        collector: dict[str, Any],
        filter_spec: dict[str, Any],
        action: dict[str, Any],
        overlap_policy: str,
        next_run_at: str | None,
    ) -> dict[str, Any]:
        self.ensure_schema()
        now = _now_iso()
        with self._connect() as conn:
            try:
                conn.execute(
                    """INSERT INTO jobs(name, enabled, schedule_kind, schedule_expr,
                        timezone, collector_json, filter_json, action_json,
                        overlap_policy, next_run_at, created_at, updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        name,
                        1 if enabled else 0,
                        schedule_kind,
                        schedule_expr,
                        timezone,
                        json.dumps(collector),
                        json.dumps(filter_spec),
                        json.dumps(action),
                        overlap_policy,
                        next_run_at,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as err:
                raise SnowError(
                    "job_already_exists",
                    f"Job {name!r} already exists.",
                    next_steps=(
                        f"Show it with 'snow-agent job show {name}', or remove it"
                        f" first with 'snow-agent job remove {name}'.",
                    ),
                ) from err
        return self.get_job(name) or {}

    def get_job(
        self, name: str, *, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        self._check_version_readonly()
        if conn is not None:
            row = conn.execute("SELECT * FROM jobs WHERE name=?", (name,)).fetchone()
            return self._job_view(row) if row is not None else None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE name=?", (name,)).fetchone()
            return self._job_view(row) if row is not None else None

    def list_jobs(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        self._check_version_readonly()
        if not self._readable():
            return []
        with self._connect() as conn:
            if enabled_only:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE enabled=1 ORDER BY name"
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM jobs ORDER BY name").fetchall()
            return [self._job_view(row) for row in rows]

    def due_jobs(self, now_iso: str) -> list[dict[str, Any]]:
        if not self._readable():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE enabled=1 AND next_run_at IS NOT NULL"
                " AND next_run_at <= ? AND active_run_id IS NULL ORDER BY next_run_at",
                (now_iso,),
            ).fetchall()
            return [self._job_view(row) for row in rows]

    def set_enabled(self, name: str, *, enabled: bool, next_run_at: str | None) -> dict[str, Any]:
        self.ensure_schema()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET enabled=?, next_run_at=?, updated_at=? WHERE name=?",
                (1 if enabled else 0, next_run_at, _now_iso(), name),
            )
            if cursor.rowcount == 0:
                raise _job_not_found(name)
        return self.get_job(name) or {}

    def update_next_run(self, name: str, next_run_at: str | None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET next_run_at=?, updated_at=? WHERE name=?",
                (next_run_at, _now_iso(), name),
            )

    def remove_job(self, name: str) -> dict[str, Any]:
        self.ensure_schema()
        job = self.get_job(name)
        if job is None:
            raise _job_not_found(name)
        if self._active_alive(job):
            raise SnowError(
                "job_running",
                f"Job {name!r} has a live run (pid {job.get('active_pid')});"
                " wait for it to finish or stop it first.",
                next_steps=(
                    f"Check 'snow-agent job history {name}' and retry shortly.",
                ),
            )
        with self._connect() as conn:
            conn.execute("DELETE FROM jobs WHERE name=?", (name,))
            conn.execute("DELETE FROM job_runs WHERE job_name=?", (name,))
        return {"removed": True, "name": name}

    @staticmethod
    def _active_alive(job: dict[str, Any]) -> bool:
        pid = job.get("active_pid")
        return bool(job.get("active_run_id")) and process_alive(
            pid, job.get("active_started_at")
        )

    def _job_view(self, row: sqlite3.Row) -> dict[str, Any]:
        job = {
            "name": row["name"],
            "enabled": bool(row["enabled"]),
            "schedule": {
                "kind": row["schedule_kind"],
                "expr": row["schedule_expr"],
                "timezone": row["timezone"],
            },
            "collector": json.loads(row["collector_json"]),
            "filter": json.loads(row["filter_json"]),
            "action": json.loads(row["action_json"]),
            "overlap_policy": row["overlap_policy"],
            "next_run_at": row["next_run_at"],
            "last_run_at": row["last_run_at"],
            "last_status": row["last_status"],
            "running": row["active_run_id"] is not None,
            "active_pid": row["active_pid"],
            "active_run_id": row["active_run_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        return job

    # ---- run lifecycle -----------------------------------------------------------

    def claim_run(self, name: str, run_id: str, *, trigger: str) -> dict[str, Any]:
        """Start one run row and mark the job active; raises on reentry."""
        self.ensure_schema()
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE name=?", (name,)).fetchone()
            if row is None:
                raise _job_not_found(name)
            if row["active_run_id"] is not None and self._active_alive(
                self._job_view(row)
            ):
                raise SnowError(
                    "job_already_running",
                    f"Job {name!r} already has a live run"
                    f" ({row['active_run_id']}, pid {row['active_pid']}).",
                    next_steps=("Wait for it, or inspect 'snow-agent job history'.",),
                )
            conn.execute(
                "INSERT INTO job_runs(run_id, job_name, trigger, state, started_at)"
                " VALUES(?,?,?,?,?)",
                (run_id, name, trigger, "running", now),
            )
            conn.execute(
                "UPDATE jobs SET active_run_id=?, active_pid=NULL,"
                " active_started_at=?, updated_at=? WHERE name=?",
                (run_id, now, now, name),
            )
        return {"run_id": run_id, "job_name": name, "trigger": trigger}

    def set_run_worker(self, run_id: str, *, pid: int, job_name: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE job_runs SET worker_pid=?, worker_started_at=? WHERE run_id=?",
                (pid, _now_iso(), run_id),
            )
            conn.execute(
                "UPDATE jobs SET active_pid=? WHERE name=?", (pid, job_name)
            )

    def finish_run(self, run_id: str, *, job_name: str, **fields: Any) -> dict[str, Any]:
        """Complete one run row and release the job's active slot."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT started_at FROM job_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            started = row["started_at"] if row else _now_iso()
            duration_ms = fields.get("duration_ms")
            if duration_ms is None:
                started_dt = _parse_iso(started)
                duration_ms = int(
                    (datetime.now(dt_timezone.utc) - started_dt).total_seconds() * 1000
                )
            conn.execute(
                """UPDATE job_runs SET state=?, finished_at=?, duration_ms=?,
                    collector_exit_code=?, collector_summary=?, filter_matched=?,
                    filter_reason=?, action_kind=?, action_result_json=?,
                    error_code=?, error_message=? WHERE run_id=?""",
                (
                    fields["state"],
                    _now_iso(),
                    duration_ms,
                    fields.get("collector_exit_code"),
                    fields.get("collector_summary"),
                    None if fields.get("filter_matched") is None
                    else int(bool(fields["filter_matched"])),
                    fields.get("filter_reason"),
                    fields.get("action_kind"),
                    (
                        json.dumps(fields["action_result"])
                        if fields.get("action_result") is not None
                        else None
                    ),
                    fields.get("error_code"),
                    fields.get("error_message"),
                    run_id,
                ),
            )
            conn.execute(
                "UPDATE jobs SET last_run_at=?, last_status=?, active_run_id=NULL,"
                " active_pid=NULL, active_started_at=NULL, updated_at=? WHERE name=?",
                (_now_iso(), fields["state"], _now_iso(), job_name),
            )
        return {"run_id": run_id, "state": fields["state"]}

    def find_run(self, run_id: str) -> dict[str, Any] | None:
        if not self._readable():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM job_runs WHERE run_id=?", (run_id,)).fetchone()
            return self._run_view(row) if row is not None else None

    def list_runs(self, name: str, limit: int) -> list[dict[str, Any]]:
        if not self._readable():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_runs WHERE job_name=?"
                " ORDER BY started_at DESC LIMIT ?",
                (name, limit),
            ).fetchall()
            return [self._run_view(row) for row in rows]

    def recent_failures(self) -> list[dict[str, Any]]:
        if not self._readable():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_name, state, finished_at FROM job_runs WHERE state IN"
                " ('failed','timed_out','job_runner_died')"
                " ORDER BY started_at DESC LIMIT 10"
            ).fetchall()
            return [self._run_view(row) for row in rows]

    def prune_runs(self, name: str, *, keep: int = RUNS_KEEP) -> int:
        """Delete history beyond the newest ``keep`` runs; returns the count."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM job_runs WHERE job_name=? AND run_id NOT IN"
                " (SELECT run_id FROM job_runs WHERE job_name=?"
                "  ORDER BY started_at DESC LIMIT ?)",
                (name, name, keep),
            )
            return cursor.rowcount

    def prune_all(self, *, keep: int = RUNS_KEEP) -> None:
        for job in self.list_jobs():
            self.prune_runs(job["name"], keep=keep)

    def _run_view(self, row: sqlite3.Row) -> dict[str, Any]:
        result_json = row["action_result_json"]
        return {
            "run_id": row["run_id"],
            "job_name": row["job_name"],
            "trigger": row["trigger"],
            "state": row["state"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
            "worker_pid": row["worker_pid"],
            "collector_exit_code": row["collector_exit_code"],
            "collector_summary": row["collector_summary"],
            "filter_matched": (
                None if row["filter_matched"] is None else bool(row["filter_matched"])
            ),
            "filter_reason": row["filter_reason"],
            "action_kind": row["action_kind"],
            "action_result": json.loads(result_json) if result_json else None,
            "error_code": row["error_code"],
            "error_message": row["error_message"],
        }


def _parse_iso(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.now(dt_timezone.utc)


def _overview_dict(
    status: str, db_path: Path, total: int, enabled: int, running: int
) -> dict[str, Any]:
    return {
        "status": status,
        "db_path": str(db_path),
        "total": total,
        "enabled": enabled,
        "running": running,
    }


def jobs_overview() -> dict[str, Any]:
    """The read-only section payload for ``config show`` (creates nothing)."""
    from .config import resolve_config_dir

    db_path = resolve_config_dir() / DB_FILENAME
    if not db_path.is_file():
        return _overview_dict("missing", db_path, 0, 0, 0)
    store = JobStore()
    try:
        store._connect(read_only=True).execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
    except sqlite3.Error as err:
        return _overview_dict("invalid", db_path, 0, 0, 0) | {"error": str(err)}
    jobs = store.list_jobs()
    return _overview_dict(
        "ok",
        db_path,
        len(jobs),
        sum(1 for job in jobs if job["enabled"]),
        sum(1 for job in jobs if job["running"]),
    )


def job_store_diagnostics(db_path: Path, *, daemon_running: bool) -> dict[str, Any]:
    """Read-only counts for the ``doctor`` jobs domain."""
    from .config import resolve_config_dir

    effective = db_path if str(db_path) else resolve_config_dir() / DB_FILENAME
    if not effective.is_file():
        return {
            "total": 0,
            "enabled": 0,
            "running": 0,
            "recent_failures": 0,
            "failed_jobs": [],
            "daemon_running": daemon_running,
        }
    store = JobStore(base_dir=effective.parent)
    conn = store._connect(read_only=True)
    try:
        total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        enabled = conn.execute("SELECT COUNT(*) FROM jobs WHERE enabled=1").fetchone()[0]
        running = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE active_run_id IS NOT NULL"
        ).fetchone()[0]
        failures = conn.execute(
            "SELECT job_name, state FROM job_runs WHERE state IN"
            " ('failed','timed_out','job_runner_died')"
            " ORDER BY started_at DESC LIMIT 10"
        ).fetchall()
    except sqlite3.Error as err:
        raise SnowError(
            "job_store_corrupt",
            f"The job store {effective} could not be read: {err}",
            next_steps=("Inspect or rebuild the file; 'snow-agent job list' reports details.",),
        ) from err
    finally:
        conn.close()
    return {
        "total": total,
        "enabled": enabled,
        "running": running,
        "recent_failures": len(failures),
        "failed_jobs": sorted({row["job_name"] for row in failures}),
        "daemon_running": daemon_running,
    }
