"""Job scheduling mounted inside the Task Daemon loop.

Two entry points, both exception-contained by the daemon: ``recover_dead_runs``
reaps runs whose worker process died (marking them ``job_runner_died``) and
``tick`` spawns one :mod:`snow_agent.runtime.job_runner` subprocess per due
enabled job. Overlap policy ``skip`` (the default) defers a job that still
has a live run. Fires never catch up: every spawn recomputes ``next_run_at``
from *now*, so a sleeping machine triggers each due job once, not N times.
"""

from __future__ import annotations

import subprocess
import uuid
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any

from . import platform_fs as fs
from . import platform_proc as pp
from .errors import SnowError
from .job_schedule import compute_next_run
from .job_store import JobStore
from .runtime_exec import module_command
from .util import process_alive


def _now() -> datetime:
    return datetime.now(dt_timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def recover_dead_runs(store: JobStore) -> int:
    """Finish runs whose worker died; returns the number reaped."""
    reaped = 0
    now = _iso(_now())
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT j.name, j.active_run_id, j.active_pid, j.active_started_at"
            " FROM jobs j WHERE j.active_run_id IS NOT NULL"
        ).fetchall()
    for row in rows:
        if process_alive(row["active_pid"], row["active_started_at"]):
            continue
        run_id = row["active_run_id"]
        store.finish_run(
            run_id,
            job_name=row["name"],
            state="job_runner_died",
            error_code="job_runner_died",
            error_message=(
                f"The runner process (pid {row['active_pid']}) died before"
                " reporting; the run was reaped by the scheduler."
            ),
        )
        store.update_next_run(row["name"], now)
        reaped += 1
    return reaped


def tick(store: JobStore, *, spawn: Any = None) -> int:
    """Scan due jobs and spawn runners; returns the number spawned."""
    now = _now()
    due = store.due_jobs(_iso(now))
    spawned = 0
    for job in due:
        if store._active_alive(job):
            continue  # overlap skip: the previous run still holds the slot
        run_id = uuid.uuid4().hex[:16]
        try:
            store.claim_run(job["name"], run_id, trigger="schedule")
        except SnowError:
            continue  # claimed concurrently or the job vanished; next tick retries
        next_at = _iso(compute_next_run(
            job["schedule"]["kind"], job["schedule"]["expr"],
            job["schedule"].get("timezone"), now,
        ))
        store.update_next_run(job["name"], next_at)
        spawner = spawn if spawn is not None else _spawn_runner
        try:
            pid = spawner(job["name"], run_id)
        except Exception as err:  # noqa: BLE001 - a failed spawn must not
            # break the daemon tick; the run row records the failure
            store.finish_run(
                run_id,
                job_name=job["name"],
                state="failed",
                error_code="job_runner_spawn_failed",
                error_message=f"Spawning the job runner failed: {type(err).__name__}",
            )
            continue
        store.set_run_worker(run_id, pid=pid, job_name=job["name"])
        spawned += 1
    return spawned


def _spawn_runner(job_name: str, run_id: str) -> int:
    """One detached runner subprocess; its log lives under logs/."""
    from .config import ensure_state_layout, resolve_config_dir

    base_dir = resolve_config_dir()
    ensure_state_layout(base_dir)
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(exist_ok=True)
    log_path = logs_dir / f"job-{run_id}.log"
    log = open(log_path, "ab", buffering=0)  # noqa: SIM115 - closed below
    try:
        fs.chmod_private(log_path, 0o600)
        proc = pp.spawn_detached(
            module_command("snow_agent.runtime.job_runner", run_id),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(base_dir) if pp.WINDOWS else "/",
        )
    finally:
        log.close()
    return proc.pid
