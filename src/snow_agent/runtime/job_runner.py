"""Job runner subprocess entry: ``python -m snow_agent.runtime.job_runner <run_id>``.

Spawned by the scheduler (or used implicitly by ``job run-now`` through the
same core loop). Loads the run row, resolves the job, executes the collect →
filter → action loop and persists the outcome. Exit codes: 0 completed /
filtered, 1 failed / timed_out / died.
"""

from __future__ import annotations

import sys

from ..core.errors import SnowError
from ..core.job_runner_core import execute_job_run
from ..core.job_store import JobStore


def main(argv: list[str]) -> int:
    args = list(argv[1:])
    if len(args) != 1:
        print(
            "usage: python -m snow_agent.runtime.job_runner <run_id>",
            file=sys.stderr,
        )
        return 2
    run_id = args[0]
    store = JobStore()
    run = store.find_run(run_id)
    if run is None:
        print(f"error[job_run_not_found]: no run {run_id!r} in the job store.", file=sys.stderr)
        return 2
    job = store.get_job(run["job_name"])
    if job is None:
        store.finish_run(
            run_id,
            job_name=run["job_name"],
            state="failed",
            error_code="job_not_found",
            error_message=f"Job {run['job_name']!r} was removed while the run was queued.",
        )
        return 1
    try:
        outcome = execute_job_run(store, job, run_id, trigger=run["trigger"])
    except SnowError as err:
        store.finish_run(
            run_id,
            job_name=job["name"],
            state="failed",
            error_code=err.code,
            error_message=err.message,
        )
        return 1
    return 0 if outcome.get("state") in ("completed", "filtered") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
