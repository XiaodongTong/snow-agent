"""Automation job lifecycle: spec building, validation and CRUD operations.

`job add` accepts a JSON/YAML ``--spec`` file (the unambiguous machine
contract) or the short terminal parameters; both converge on one validated
spec shape here before anything is written. Name validation reuses the
shared resource-name rules; collectors and actions resolve their
registered commands, hosts and agent targets up front so a broken job can
never enter the store.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path
from typing import Any

import yaml

from .config import validate_command_name
from .errors import SnowError
from .job_filter import validate_filter
from .job_runner_core import execute_job_run
from .job_schedule import compute_next_run, validate_schedule_kind, validate_timezone
from .job_store import OVERLAP_POLICIES, JobStore

_SCHEDULE_KEYS = ("kind", "expr", "timezone")


def _now() -> datetime:
    return datetime.now(dt_timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _invalid_name() -> SnowError:
    return SnowError(
        "invalid_job_name",
        "Job names must be 1-64 chars: letters, digits, '.', '_' or '-',"
        " starting with a letter or digit.",
        next_steps=("Pick a short name like 'nightly-check' or 'inbox.alert'.",),
    )


def load_spec_file(path: str | Path) -> dict[str, Any]:
    """Read a JSON or YAML job spec file."""
    file_path = Path(path)
    try:
        raw = file_path.read_bytes()
    except OSError as err:
        raise SnowError(
            "invalid_job_spec",
            f"The spec file {file_path} could not be read: {err}",
            next_steps=("Check the path and permissions on this machine.",),
        ) from err
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise SnowError(
            "invalid_job_spec",
            f"The spec file {file_path} is not valid UTF-8 text.",
        ) from err
    try:
        document = json.loads(text)
    except ValueError:
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError as err:
            raise SnowError(
                "invalid_job_spec",
                f"The spec file {file_path} is neither valid JSON nor YAML: {err}",
            ) from err
    if not isinstance(document, dict):
        raise SnowError(
            "invalid_job_spec",
            f"The spec file {file_path} must contain a mapping.",
            next_steps=("Write the spec as {schedule, collector, filter, action}.",),
        )
    return document


def build_spec(
    *,
    name: str,
    spec_file: str | None,
    every: str | None,
    cron: str | None,
    tz: str | None,
    collect_command: str | None,
    filter_mode: str | None,
    filter_pattern: str | None,
    filter_value: str | None,
    action_kind: str | None,
    action_command: str | None,
    action_task: str | None,
    action_cwd: str | None,
    action_agent: str | None,
    action_host: str | None,
    overlap: str | None,
    disabled: bool,
) -> dict[str, Any]:
    """Validate CLI inputs into one normalized job spec (nothing persisted)."""
    try:
        validate_command_name(name)
    except SnowError as err:
        raise SnowError(
            "invalid_job_name",
            err.message,
            next_steps=(
                "Use 1-64 chars: letters, digits, '.', '_' or '-', starting"
                " with a letter or digit.",
            ),
        ) from err

    document = load_spec_file(spec_file) if spec_file else {}

    # ---- schedule ---------------------------------------------------------
    inline_schedule = every is not None or cron is not None
    if inline_schedule and document.get("schedule"):
        raise SnowError(
            "invalid_job_spec",
            "Pass either --spec or the inline schedule parameters, not both.",
            next_steps=("Drop --every/--cron or remove 'schedule' from the spec file.",),
        )
    raw_schedule = dict(document.get("schedule") or {})
    if inline_schedule:
        raw_schedule = {"kind": "interval" if every is not None else "cron",
                        "expr": every if every is not None else cron}
    kind = validate_schedule_kind(raw_schedule.get("kind"))
    expr = raw_schedule.get("expr")
    if not isinstance(expr, str) or not expr.strip():
        raise SnowError(
            "invalid_job_spec",
            "The schedule needs a non-empty 'expr' (--every DURATION or --cron EXPR).",
        )
    zone = raw_schedule.get("timezone", tz)
    zone = validate_timezone(zone if isinstance(zone, str) else None)
    if kind == "interval":
        from .job_schedule import validate_interval

        validate_interval(expr)
    else:
        from .job_schedule import validate_cron

        validate_cron(expr)

    # ---- collector / filter / action ---------------------------------------
    raw_collector = dict(document.get("collector") or {})
    if collect_command is not None:
        if raw_collector:
            raise SnowError(
                "invalid_job_spec",
                "Pass either --collect-command or a 'collector' in the spec file, not both.",
            )
        raw_collector = {"kind": "command", "name": collect_command}
    collector = _validate_collector(raw_collector)
    raw_filter = dict(document.get("filter") or {})
    if filter_mode is not None:
        if raw_filter:
            raise SnowError(
                "invalid_job_spec",
                "Pass either --filter-mode/--filter-pattern or a 'filter' in the spec, not both.",
            )
        raw_filter = {"mode": filter_mode}
        if filter_pattern is not None:
            raw_filter["pattern"] = filter_pattern
        if filter_value is not None:
            raw_filter["value"] = _coerce_scalar(filter_value)
    filter_spec = validate_filter(raw_filter)
    raw_action = dict(document.get("action") or {})
    if action_kind is not None:
        if raw_action:
            raise SnowError(
                "invalid_job_spec",
                "Pass either the --action-* parameters or an 'action' in the spec, not both.",
            )
        raw_action = {"kind": action_kind}
        for key, value in (
            ("name", action_command),
            ("task_template", action_task),
            ("cwd", action_cwd),
            ("agent", action_agent),
            ("host", action_host),
        ):
            if value is not None:
                raw_action[key] = value
    action = _validate_action(raw_action)

    overlap_policy = overlap or document.get("overlap_policy") or "skip"
    if overlap_policy not in OVERLAP_POLICIES:
        raise SnowError(
            "invalid_job_spec",
            f"Unknown overlap_policy {overlap_policy!r}; expected skip or allow.",
        )
    return {
        "name": name,
        "enabled": not disabled,
        "schedule": {"kind": kind, "expr": expr, "timezone": zone},
        "collector": collector,
        "filter": filter_spec,
        "action": action,
        "overlap_policy": overlap_policy,
    }


def _coerce_scalar(value: str) -> Any:
    """Best-effort JSON scalar for ``--filter-value``."""
    for candidate in (value, f'"{value}"'):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return value


def _validate_collector(spec: dict[str, Any]) -> dict[str, Any]:
    kind = spec.get("kind")
    if kind == "command":
        from .services import resolve_command

        if not isinstance(spec.get("name"), str) or not spec["name"]:
            raise SnowError(
                "invalid_job_spec",
                "A command collector needs a registered command 'name'.",
            )
        cmd = resolve_command(spec["name"])  # command_not_found surfaces here
        args = spec.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise SnowError(
                "invalid_job_spec",
                "Collector 'args' must be a list of strings.",
            )
        timeout = spec.get("timeout_s", 60.0)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise SnowError(
                "invalid_job_spec",
                "Collector 'timeout_s' must be a positive number.",
            )
        return {"kind": "command", "name": cmd.name, "args": args, "timeout_s": timeout}
    if kind == "exec":
        from .models import validate_target_argv

        argv = spec.get("argv")
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            raise SnowError(
                "invalid_job_spec",
                "An exec collector needs 'argv' as a list of strings.",
                next_steps=("Write argv like [\"git\", \"status\", \"--porcelain\"].",),
            )
        validate_target_argv(tuple(argv))
        timeout = spec.get("timeout_s", 60.0)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise SnowError(
                "invalid_job_spec",
                "Collector 'timeout_s' must be a positive number.",
            )
        out = {"kind": "exec", "argv": argv, "timeout_s": timeout}
        if spec.get("cwd") is not None:
            if not isinstance(spec["cwd"], str):
                raise SnowError(
                    "invalid_job_spec", "Collector 'cwd' must be a string path."
                )
            out["cwd"] = spec["cwd"]
        return out
    raise SnowError(
        "invalid_job_spec",
        f"Unknown collector kind {kind!r}; expected 'command' or 'exec'.",
    )


def _validate_action(spec: dict[str, Any]) -> dict[str, Any]:
    kind = spec.get("kind")
    if kind in ("command", "exec"):
        if kind == "command":
            from .services import resolve_command

            if not isinstance(spec.get("name"), str) or not spec["name"]:
                raise SnowError(
                    "invalid_job_spec",
                    "A command action needs the registered command 'name'.",
                )
            resolve_command(spec["name"])
            args = spec.get("args", [])
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise SnowError(
                    "invalid_job_spec", "Action 'args' must be a list of strings."
                )
            return {"kind": "command", "name": spec["name"], "args": args}
        from .models import validate_target_argv

        argv = spec.get("argv")
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            raise SnowError(
                "invalid_job_spec",
                "An exec action needs 'argv' as a list of strings.",
            )
        validate_target_argv(tuple(argv))
        return {"kind": "exec", "argv": argv}
    if kind == "agent":
        if not isinstance(spec.get("task_template"), str) or not spec["task_template"].strip():
            raise SnowError(
                "invalid_job_spec",
                "An agent action needs a non-empty 'task_template'.",
                next_steps=(
                    "Use {{collector_stdout}} in the template to embed the"
                    " collector output.",
                ),
            )
        out = {"kind": "agent", "task_template": spec["task_template"]}
        for key in ("cwd", "model", "config_path"):
            if spec.get(key) is not None:
                out[key] = spec[key]
        return out
    if kind == "delegate":
        from .agent_adapters import validate_agent_name

        if not isinstance(spec.get("task_template"), str) or not spec["task_template"].strip():
            raise SnowError(
                "invalid_job_spec",
                "A delegate action needs a non-empty 'task_template'.",
            )
        if not isinstance(spec.get("cwd"), str) or not spec["cwd"]:
            raise SnowError(
                "invalid_job_spec",
                "A delegate action needs a 'cwd' workspace path.",
            )
        try:
            validate_agent_name(spec.get("agent"))
        except SnowError as err:
            raise SnowError(
                "unknown_agent",
                err.message,
                next_steps=err.next_steps
                or ("Run 'snow-agent delegate targets' to list the deliverable agents.",),
            ) from err
        host = spec.get("host") or "local"
        if host != "local":
            from .config import ConfigStore

            store = ConfigStore()
            hosts = store.load().hosts if store.config_path.exists() else []
            if not any(item.name == host for item in hosts):
                raise SnowError(
                    "host_not_found",
                    f"Host {host!r} is not registered.",
                    next_steps=(
                        "Run 'snow-agent host list' to see registered devices.",
                        "Pair one with 'snow-agent host pair <address> <name>'.",
                    ),
                )
        out = {
            "kind": "delegate",
            "task_template": spec["task_template"],
            "cwd": spec["cwd"],
            "agent": spec["agent"],
            "host": host,
        }
        for key in ("workflow", "title", "provider", "model", "reasoning", "deliver_from"):
            if spec.get(key) is not None:
                out[key] = spec[key]
        out["fast"] = bool(spec.get("fast"))
        return out
    raise SnowError(
        "invalid_job_spec",
        f"Unknown action kind {kind!r}; expected command, exec, agent or delegate.",
    )


# ---- lifecycle -----------------------------------------------------------------


def add_job(store: JobStore, spec: dict[str, Any]) -> dict[str, Any]:
    """Persist one validated spec and compute its first ``next_run_at``."""
    next_at = None
    if spec["enabled"]:
        next_at = _iso(
            compute_next_run(
                spec["schedule"]["kind"],
                spec["schedule"]["expr"],
                spec["schedule"]["timezone"],
                _now(),
            )
        )
    return store.add_job(
        name=spec["name"],
        enabled=spec["enabled"],
        schedule_kind=spec["schedule"]["kind"],
        schedule_expr=spec["schedule"]["expr"],
        timezone=spec["schedule"]["timezone"],
        collector=spec["collector"],
        filter_spec=spec["filter"],
        action=spec["action"],
        overlap_policy=spec["overlap_policy"],
        next_run_at=next_at,
    )


def list_jobs(store: JobStore, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    return store.list_jobs(enabled_only=enabled_only)


def show_job(store: JobStore, name: str) -> dict[str, Any]:
    job = store.get_job(name)
    if job is None:
        raise SnowError(
            "job_not_found",
            f"Job {name!r} is not defined.",
            next_steps=("Run 'snow-agent job list' to see the configured jobs.",),
        )
    return job


def enable_job(store: JobStore, name: str) -> dict[str, Any]:
    job = show_job(store, name)
    next_at = _iso(
        compute_next_run(
            job["schedule"]["kind"], job["schedule"]["expr"],
            job["schedule"]["timezone"], _now(),
        )
    )
    return store.set_enabled(name, enabled=True, next_run_at=next_at)


def disable_job(store: JobStore, name: str) -> dict[str, Any]:
    show_job(store, name)
    return store.set_enabled(name, enabled=False, next_run_at=None)


def remove_job(store: JobStore, name: str) -> dict[str, Any]:
    show_job(store, name)
    return store.remove_job(name)


def job_history(store: JobStore, name: str, limit: int) -> dict[str, Any]:
    job = show_job(store, name)
    if not 1 <= limit <= 100:
        raise SnowError(
            "invalid_option_value",
            f"The --limit value must be between 1 and 100, got {limit}.",
            next_steps=("Pick a page size of at most 100 runs.",),
        )
    return {"job": job, "runs": store.list_runs(name, limit)}


def run_now(store: JobStore, name: str) -> dict[str, Any]:
    """Foreground one-shot run (trigger=manual) with reentry protection."""
    job = show_job(store, name)
    run_id = uuid.uuid4().hex[:16]
    store.claim_run(name, run_id, trigger="manual")
    store.set_run_worker(run_id, pid=os.getpid(), job_name=name)
    try:
        execute_job_run(store, job, run_id, trigger="manual")
    except SnowError as err:
        store.finish_run(
            run_id,
            job_name=name,
            state="failed",
            error_code=err.code,
            error_message=err.message,
        )
    except Exception as err:  # noqa: BLE001 - any crash still ends the run row
        store.finish_run(
            run_id,
            job_name=name,
            state="failed",
            error_code="job_run_failed",
            error_message=f"The run failed unexpectedly: {type(err).__name__}",
        )
    finally:
        store.prune_runs(name)
    run = store.find_run(run_id)
    return run or {}
