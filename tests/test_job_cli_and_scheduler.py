"""Job CLI lifecycle and scheduler integration tests.

Everything runs against an isolated SNOW_AGENT_CONFIG_DIR: job definitions
land in that directory's jobs.sqlite3, registered commands come from the
same directory's config.json, and delegate actions drop into the local
tasks.sqlite3 through the standard submission path. The scheduler is
exercised in-process with a controllable spawn seam plus one real
subprocess round via the actual runner entry point.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core.config import ConfigStore
from snow_agent.core.job_scheduler import recover_dead_runs, tick
from snow_agent.core.job_store import JobStore
from snow_agent.core.task_store import TaskStore


@pytest.fixture
def store(snow_config: Path) -> JobStore:
    return JobStore()


def _register_command(name: str = "echo-cmd") -> None:
    ConfigStore().add_command(name, "local", "hostname" if os.name == "nt" else "/bin/echo", None)


def _collect(text: str) -> list[str]:
    return [sys.executable, "-c", "import sys; print(sys.argv[1])", text]


def _spec(
    name: str,
    *,
    collector: dict[str, Any],
    action: dict[str, Any],
    filter_spec: dict[str, Any] | None = None,
    every: str = "1h",
    enabled: bool = True,
) -> dict[str, Any]:
    """A directly built spec (build_spec's validation is covered by the CLI tests)."""
    return {
        "name": name,
        "enabled": enabled,
        "schedule": {"kind": "interval", "expr": every, "timezone": "local"},
        "collector": collector,
        "filter": filter_spec or {"mode": "always", "expect_exit_codes": [0], "negate": False},
        "action": action,
        "overlap_policy": "skip",
    }


ECHO_COLLECTOR = {"kind": "exec", "argv": _collect("hi"), "timeout_s": 20}
ECHO_ACTION = {"kind": "command", "name": "echo-cmd"}


def _add_simple_job(
    store: JobStore,
    name: str = "demo",
    *,
    every: str = "1h",
) -> dict[str, Any]:
    _register_command()
    return job_add(store, _spec(name, collector=ECHO_COLLECTOR, action=ECHO_ACTION, every=every))


def _force_due(store: JobStore, name: str) -> None:
    store.update_next_run(name, "2020-01-01T00:00:00+00:00")


def job_add(store: JobStore, spec: dict[str, Any]) -> dict[str, Any]:
    from snow_agent.core.job_ops import add_job

    return add_job(store, spec)



# ---- CLI lifecycle ----------------------------------------------------------------


def test_job_add_list_show_enable_disable_remove_lifecycle(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _register_command()
    code = run_cli([
        "job", "add", "demo", "--every", "30m", "--collect-command", "echo-cmd",
        "--filter-mode", "stdout_nonempty", "--action-kind", "command",
        "--action-command", "echo-cmd", "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    job = payload["job"]
    assert job["name"] == "demo"
    assert job["enabled"] is True
    assert job["schedule"] == {"kind": "interval", "expr": "30m", "timezone": "local"}
    assert job["next_run_at"] is not None
    assert job["running"] is False

    # duplicate name fails structurally
    code = run_cli(["job", "add", "demo", "--every", "1h", "--collect-command",
                    "echo-cmd", "--action-kind", "command",
                    "--action-command", "echo-cmd", "--json"])
    assert code == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "job_already_exists"

    # list / show
    code = run_cli(["job", "list", "--json"])
    assert code == 0
    assert [item["name"] for item in json.loads(capsys.readouterr().out)["jobs"]] == ["demo"]
    code = run_cli(["job", "show", "demo", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["job"]["name"] == "demo"

    # disable clears next_run_at; enable recomputes it
    code = run_cli(["job", "disable", "demo", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["job"]["next_run_at"] is None
    code = run_cli(["job", "enable", "demo", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["job"]["next_run_at"] is not None

    # remove
    code = run_cli(["job", "remove", "demo", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True
    code = run_cli(["job", "show", "demo", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "job_not_found"


def test_job_add_validates_name_schedule_and_references(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _register_command()
    cases = [
        (["job", "add", "bad name!", "--every", "1h", "--collect-command", "echo-cmd",
          "--action-kind", "command", "--action-command", "echo-cmd"], "invalid_job_name"),
        (["job", "add", "ok-name", "--every", "5s", "--collect-command", "echo-cmd",
          "--action-kind", "command", "--action-command", "echo-cmd"], "invalid_schedule"),
        (["job", "add", "ok-name", "--cron", "61 * * * *", "--collect-command", "echo-cmd",
          "--action-kind", "command", "--action-command", "echo-cmd"], "invalid_schedule"),
        (["job", "add", "ok-name", "--every", "1h", "--collect-command", "no-such-cmd",
          "--action-kind", "command", "--action-command", "echo-cmd"], "command_not_found"),
        (["job", "add", "ok-name", "--every", "1h", "--collect-command", "echo-cmd",
          "--action-kind", "command", "--action-command", "no-such-cmd"], "command_not_found"),
        (["job", "add", "ok-name", "--every", "1h", "--collect-command", "echo-cmd",
          "--action-kind", "delegate", "--action-agent", "ghost",
          "--action-task", "do it", "--action-cwd", "/tmp"], "unknown_agent"),
        (["job", "add", "ok-name", "--every", "1h", "--collect-command", "echo-cmd",
          "--filter-mode", "regex", "--filter-pattern", "(",
          "--action-kind", "command", "--action-command", "echo-cmd"], "invalid_job_spec"),
    ]
    for argv, expected_code in cases:
        code = run_cli([*argv, "--json"])
        assert code == 1, argv
        payload = json.loads(capsys.readouterr().out)
        assert payload["error"]["code"] == expected_code, argv
        assert not store.list_jobs()


def test_job_add_spec_file_yaml_and_json(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore, tmp_path: Path
) -> None:
    _register_command()
    spec_path = tmp_path / "job.yaml"
    spec_path.write_text(
        "schedule:\n"
        "  kind: cron\n"
        "  expr: '*/15 9-18 * * 1-5'\n"
        "  timezone: Asia/Shanghai\n"
        "collector:\n"
        "  kind: exec\n"
        "  argv: ['/bin/echo', 'hello']\n"
        "  timeout_s: 20\n"
        "filter:\n"
        "  mode: json_path\n"
        "  path: unread\n"
        "  op: nonempty\n"
        "action:\n"
        "  kind: command\n"
        "  name: echo-cmd\n"
        "overlap_policy: skip\n",
        encoding="utf-8",
    )
    code = run_cli(["job", "add", "spec-job", "--spec", str(spec_path), "--json"])
    assert code == 0
    job = json.loads(capsys.readouterr().out)["job"]
    assert job["schedule"]["timezone"] == "Asia/Shanghai"
    assert job["collector"] == {"kind": "exec", "argv": ["/bin/echo", "hello"], "timeout_s": 20}
    assert job["filter"]["mode"] == "json_path"

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    code = run_cli(["job", "add", "broken-job", "--spec", str(broken), "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_job_spec"


def test_job_run_now_exec_collector_and_json_path_action(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _register_command()
    # The collector exits 0 with JSON; the json_path filter matches; the
    # command action receives the collector stdout on stdin.
    job = job_add(
        store,
        _spec(
            "matched",
            collector={"kind": "exec", "argv": _collect('{"unread": 7}'), "timeout_s": 20},
            filter_spec={"mode": "json_path", "path": "unread", "op": "gt", "value": 3},
            action={"kind": "command", "name": "echo-cmd"},
        ),
    )
    assert job["name"] == "matched"
    code = run_cli(["job", "run-now", "matched", "--json"])
    assert code == 0
    run_row = json.loads(capsys.readouterr().out)["run"]
    assert run_row["state"] == "completed"
    assert run_row["filter_matched"] is True
    assert run_row["trigger"] == "manual"
    assert run_row["collector_exit_code"] == 0
    assert run_row["action_kind"] == "command"
    assert run_row["action_result"]["exit_code"] == 0

    # A filter non-match records 'filtered' and never runs the action.
    job_add(
        store,
        _spec(
            "quiet",
            collector={"kind": "exec", "argv": _collect('{"unread": 0}'), "timeout_s": 20},
            filter_spec={"mode": "json_path", "path": "unread", "op": "gt", "value": 3},
            action={"kind": "command", "name": "echo-cmd"},
        ),
    )
    code = run_cli(["job", "run-now", "quiet", "--json"])
    assert code == 0
    run_row = json.loads(capsys.readouterr().out)["run"]
    assert run_row["state"] == "filtered"
    assert run_row["filter_matched"] is False
    assert run_row["action_kind"] is None

    code = run_cli(["job", "history", "quiet", "--limit", "5", "--json"])
    assert code == 0
    history = json.loads(capsys.readouterr().out)
    assert [run["state"] for run in history["runs"]] == ["filtered"]
    assert history["job"]["last_status"] == "filtered"


def test_job_history_limit_bounds_and_errors(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _add_simple_job(store, "hist")
    code = run_cli(["job", "history", "hist", "--limit", "101", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_option_value"
    code = run_cli(["job", "history", "ghost", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "job_not_found"


def test_job_remove_refuses_while_run_alive(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _add_simple_job(store, "busy")
    run_id = "fake-run"
    store.claim_run("busy", run_id, trigger="schedule")
    store.set_run_worker(run_id, pid=os.getpid(), job_name="busy")
    code = run_cli(["job", "remove", "busy", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "job_running"
    store.finish_run(run_id, job_name="busy", state="completed")
    code = run_cli(["job", "remove", "busy", "--json"])
    assert code == 0


def test_job_run_now_reentry_guard(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _add_simple_job(store, "guarded")
    store.claim_run("guarded", "live-run", trigger="schedule")
    store.set_run_worker("live-run", pid=os.getpid(), job_name="guarded")
    code = run_cli(["job", "run-now", "guarded", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "job_already_running"


@pytest.mark.parametrize("agent", ["snow", "codex", "cursor", "grok", "grok-build"])
def test_job_delegate_action_lands_in_task_fifo(
    snow_config: Path,
    capsys: pytest.CaptureFixture,
    store: JobStore,
    agent: str,
    request: pytest.FixtureRequest,
) -> None:
    """A delegate action submits through the daemon like any other caller."""
    from snow_agent.runtime.daemon import DaemonControl

    if agent != "snow":
        request.getfixturevalue("fake_codex_bin" if agent == "codex" else "fake_grok_bin")
    _register_command()
    workspace = snow_config.parent / "ws"
    workspace.mkdir(exist_ok=True)
    job_add(
        store,
        _spec(
            "delegating",
            collector={"kind": "exec", "argv": _collect("collector output"), "timeout_s": 20},
            action={
                "kind": "delegate",
                "agent": agent,
                "cwd": str(workspace),
                "task_template": "handle {{collector_stdout}}",
                "title": "job run",
            },
        ),
    )
    control = DaemonControl()
    assert control.start()["started"] is True
    try:
        code = run_cli(["job", "run-now", "delegating", "--json"])
        assert code == 0
        run_row = json.loads(capsys.readouterr().out)["run"]
        assert run_row["state"] == "completed"
        task_id = run_row["action_result"]["task_id"]
        assert task_id
    finally:
        control.stop()

    # The task entered the standard delegation store and carries the input.
    tasks = TaskStore()
    task = tasks.find_task(task_id)
    assert task is not None
    assert task["agent"] == agent
    # The submission carried the job idempotency key into the requests table.
    import sqlite3

    conn = sqlite3.connect(tasks.db_path)
    try:
        row = conn.execute(
            "SELECT task_id FROM requests WHERE key=?",
            (f"job-delegating-{run_row['run_id']}",),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] == task_id
    input_path = snow_config / "tasks" / task_id / "input.md"
    assert "collector output" in input_path.read_text(encoding="utf-8")


def test_job_delegate_without_daemon_fails_structurally(
    snow_config: Path, capsys: pytest.CaptureFixture, store: JobStore
) -> None:
    _register_command()
    workspace = snow_config.parent / "ws"
    workspace.mkdir(exist_ok=True)
    job_add(
        store,
        _spec(
            "delegating",
            collector={"kind": "exec", "argv": _collect("collector output"), "timeout_s": 20},
            action={
                "kind": "delegate",
                "agent": "codex",
                "cwd": str(workspace),
                "task_template": "handle {{collector_stdout}}",
            },
        ),
    )
    code = run_cli(["job", "run-now", "delegating", "--json"])
    assert code == 1
    run_row = json.loads(capsys.readouterr().out)["run"]
    assert run_row["state"] == "failed"
    assert run_row["error_code"] == "daemon_not_running"


def test_job_store_version_guard(snow_config: Path, capsys: pytest.CaptureFixture) -> None:
    store = JobStore()
    store.ensure_schema()
    import sqlite3

    conn = sqlite3.connect(store.db_path)
    conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    code = run_cli(["job", "list", "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "job_store_version_too_new"


def test_job_runs_are_pruned_to_window(snow_config: Path) -> None:
    store = JobStore()
    _add_simple_job(store, "pruned")
    for index in range(105):
        run_id = f"run-{index:04d}"
        store.claim_run("pruned", run_id, trigger="schedule")
        store.finish_run(run_id, job_name="pruned", state="completed")
    store.prune_all()
    assert len(store.list_runs("pruned", 200)) == 100


# ---- scheduler -----------------------------------------------------------------


def test_scheduler_spawns_due_jobs_and_recomputes_next_run(
    snow_config: Path, store: JobStore
) -> None:
    _add_simple_job(store, "due-job", every="10s")
    store.update_next_run("due-job", "2020-01-01T00:00:00+00:00")  # already due
    spawned: list[tuple[str, str]] = []
    count = tick(store, spawn=lambda name, run_id: spawned.append((name, run_id)) or 4242)
    assert count == 1
    assert spawned and spawned[0][0] == "due-job"
    job = store.get_job("due-job")
    assert job is not None and job["running"] is True
    # next_run_at moved strictly forward from "now" (no catch-up storms).
    from datetime import datetime
    from datetime import timezone as dt_timezone

    assert job["next_run_at"] > datetime.now(dt_timezone.utc).isoformat(timespec="seconds")
    # The run row exists and references the spawned worker pid.
    run = store.find_run(spawned[0][1])
    assert run is not None and run["state"] == "running"
    assert run["worker_pid"] == 4242


def test_scheduler_skips_running_and_disabled_jobs(snow_config: Path, store: JobStore) -> None:
    _add_simple_job(store, "enabled-job", every="10s")
    job_add(store, _spec(
        "disabled-job", collector={"kind": "command", "name": "echo-cmd"},
        action={"kind": "command", "name": "echo-cmd"}, every="10s", enabled=False,
    ))
    # Overlap: a live run blocks the second spawn of the same job.
    _force_due(store, "enabled-job")
    _force_due(store, "disabled-job")
    run_id = "live"
    store.claim_run("enabled-job", run_id, trigger="schedule")
    store.set_run_worker(run_id, pid=os.getpid(), job_name="enabled-job")
    assert tick(store, spawn=lambda name, run_id: 1) == 0
    store.finish_run(run_id, job_name="enabled-job", state="completed")
    _force_due(store, "enabled-job")
    # Now one spawn happens: for enabled-job, none for the disabled one.
    spawned: list[str] = []
    tick(store, spawn=lambda name, run_id: spawned.append(name) or 1)
    assert spawned == ["enabled-job"]


def test_scheduler_dead_runner_is_reaped(snow_config: Path, store: JobStore) -> None:
    _add_simple_job(store, "died", every="1h")
    run_id = "dead-run"
    store.claim_run("died", run_id, trigger="schedule")
    store.set_run_worker(run_id, pid=999999999, job_name="died")
    # pid 999999999 cannot exist; give the row a stale started_at so the
    # identity check is a plain dead-pid case.
    import sqlite3

    conn = sqlite3.connect(store.db_path)
    conn.execute(
        "UPDATE job_runs SET worker_started_at=? WHERE run_id=?",
        ("Mon Jan  1 00:00:00 2024", run_id),
    )
    conn.execute(
        "UPDATE jobs SET active_started_at=? WHERE name='died'",
        ("Mon Jan  1 00:00:00 2024",),
    )
    conn.commit()
    conn.close()

    assert recover_dead_runs(store) == 1
    run = store.find_run(run_id)
    assert run is not None
    assert run["state"] == "job_runner_died"
    assert run["error_code"] == "job_runner_died"
    job = store.get_job("died")
    assert job is not None and job["running"] is False
    assert job["next_run_at"] is not None  # rescheduled from now
    # A second pass finds nothing left to reap.
    assert recover_dead_runs(store) == 0


def test_scheduler_real_subprocess_run(snow_config: Path, store: JobStore) -> None:
    """One real runner subprocess completes the closed loop end to end."""
    _add_simple_job(store, "real", every="1h")
    assert tick(store) == 0  # not due yet (1h interval just scheduled)
    _force_due(store, "real")
    assert tick(store) == 1
    deadline = time.monotonic() + 15
    states: list[str] = []
    while time.monotonic() < deadline:
        runs = store.list_runs("real", 1)
        states = [run["state"] for run in runs]
        if states and states[0] != "running":
            break
        time.sleep(0.25)
    assert states == ["completed"], states


def test_job_failure_does_not_break_scheduler(snow_config: Path, store: JobStore) -> None:
    """A corrupt job row degrades the tick, never raises out of it."""
    _add_simple_job(store, "ok-job", every="1h")
    import sqlite3

    store.ensure_schema()
    conn = sqlite3.connect(store.db_path)
    conn.execute(
        "INSERT INTO jobs(name, enabled, schedule_kind, schedule_expr, timezone,"
        " collector_json, filter_json, action_json, overlap_policy, created_at,"
        " updated_at) VALUES('broken', 1, 'cron', 'bad expr', NULL, '{invalid',"
        " '{}', '{}', 'skip', '2026-01-01', '2026-01-01')"
    )
    conn.commit()
    conn.close()
    # The daemon wraps ticks in an exception boundary; here the equivalent
    # guarantee is that the tick reports per-job failures without losing the
    # healthy jobs. A broken row is skipped by due_jobs/claim handling.
    spawned: list[str] = []
    try:
        _force_due(store, "ok-job")
        tick(store, spawn=lambda name, run_id: spawned.append(name) or 1)
    except Exception as err:  # noqa: BLE001 - the daemon's boundary would catch
        raise AssertionError("tick must not raise on a broken job row") from err
    assert "ok-job" in spawned
