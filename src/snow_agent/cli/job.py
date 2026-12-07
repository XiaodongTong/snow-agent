"""CLI handlers for the ``job`` command family."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core import job_ops
from ..core.job_schedule import schedule_label
from ..core.job_store import JobStore
from ..core.util import parse_int
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _store() -> JobStore:
    return JobStore()


def _emit(parsed: ParsedInvocation, payload: dict[str, Any]) -> None:
    if parsed.options.get("--json"):
        emit_json(success_envelope(payload))


def _cmd_job_add(parsed: ParsedInvocation) -> int:
    name = parsed.arguments.get("NAME")
    if not name:
        raise ValueError("NAME argument missing")  # guarded by the declaration
    spec = job_ops.build_spec(
        name=name,
        spec_file=parsed.options.get("--spec"),
        every=parsed.options.get("--every"),
        cron=parsed.options.get("--cron"),
        tz=parsed.options.get("--tz"),
        collect_command=parsed.options.get("--collect-command"),
        filter_mode=parsed.options.get("--filter-mode"),
        filter_pattern=parsed.options.get("--filter-pattern"),
        filter_value=parsed.options.get("--filter-value"),
        action_kind=parsed.options.get("--action-kind"),
        action_command=parsed.options.get("--action-command"),
        action_task=parsed.options.get("--action-task"),
        action_cwd=parsed.options.get("--action-cwd"),
        action_agent=parsed.options.get("--action-agent"),
        action_host=parsed.options.get("--action-host"),
        overlap=parsed.options.get("--overlap"),
        disabled=bool(parsed.options.get("--disabled")),
    )
    job = job_ops.add_job(_store(), spec)
    _emit(parsed, {"job": job})
    if not parsed.options.get("--json"):
        print(_job_line(job))
        print("  next: snow-agent job show " + job["name"])
    return 0


def _cmd_job_list(parsed: ParsedInvocation) -> int:
    jobs = job_ops.list_jobs(_store(), enabled_only=bool(parsed.options.get("--enabled-only")))
    _emit(parsed, {"jobs": jobs})
    if not parsed.options.get("--json"):
        if not jobs:
            print("no jobs configured")
            print("  next: snow-agent job add NAME --every 5m --collect-command NAME ...")
            return 0
        for job in jobs:
            print(_job_line(job))
    return 0


def _job_line(job: dict[str, Any]) -> str:
    schedule = schedule_label(
        job["schedule"]["kind"], job["schedule"]["expr"], job["schedule"].get("timezone")
    )
    state = "running" if job["running"] else ("enabled" if job["enabled"] else "disabled")
    last = job.get("last_status") or "-"
    return (
        f"{job['name']}: {schedule} [{state}]"
        f" next={job.get('next_run_at') or '-'} last={last}"
    )


def _cmd_job_show(parsed: ParsedInvocation) -> int:
    job = job_ops.show_job(_store(), parsed.arguments["NAME"])
    _emit(parsed, {"job": job})
    if not parsed.options.get("--json"):
        print(_job_line(job))
        for section in ("collector", "filter", "action"):
            print(f"{section}: {_compact(job[section])}")
        print(f"overlap policy: {job['overlap_policy']}")
        print(f"created: {job['created_at']}  updated: {job['updated_at']}")
    return 0


def _compact(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _cmd_job_enable(parsed: ParsedInvocation) -> int:
    job = job_ops.enable_job(_store(), parsed.arguments["NAME"])
    _emit(parsed, {"job": job})
    if not parsed.options.get("--json"):
        print(_job_line(job))
    return 0


def _cmd_job_disable(parsed: ParsedInvocation) -> int:
    job = job_ops.disable_job(_store(), parsed.arguments["NAME"])
    _emit(parsed, {"job": job})
    if not parsed.options.get("--json"):
        print(_job_line(job))
    return 0


def _cmd_job_run_now(parsed: ParsedInvocation) -> int:
    run = job_ops.run_now(_store(), parsed.arguments["NAME"])
    _emit(parsed, {"run": run})
    if not parsed.options.get("--json"):
        print(_run_line(run))
        for step in _run_next_steps(run):
            print(f"  next: {step}")
    return 0 if run.get("state") in ("completed", "filtered") else 1


def _run_line(run: dict[str, Any]) -> str:
    parts = [
        f"run {run['run_id']} of {run['job_name']}: {run['state']}",
        f"duration={run.get('duration_ms')}ms",
    ]
    if run.get("filter_reason"):
        parts.append(f"filter={run['filter_reason']}")
    if run.get("error_code"):
        parts.append(f"error={run['error_code']}")
    return " ".join(parts)


def _run_next_steps(run: dict[str, Any]) -> list[str]:
    if run["state"] in ("completed", "filtered"):
        return [f"snow-agent job history {run['job_name']} --limit 5"]
    return [
        f"snow-agent job history {run['job_name']} --limit 5",
        f"Inspect the runner log under the config dir (logs/job-{run['run_id']}.log).",
    ]


def _cmd_job_history(parsed: ParsedInvocation) -> int:
    raw_limit = parsed.options.get("--limit")
    limit = parse_int(raw_limit, default=20, name="--limit")
    result = job_ops.job_history(_store(), parsed.arguments["NAME"], limit)
    _emit(parsed, {"job": result["job"], "runs": result["runs"]})
    if not parsed.options.get("--json"):
        if not result["runs"]:
            print("no runs recorded yet")
            return 0
        for run in result["runs"]:
            print(_run_line(run))
    return 0


def _cmd_job_remove(parsed: ParsedInvocation) -> int:
    result = job_ops.remove_job(_store(), parsed.arguments["NAME"])
    _emit(parsed, result)
    if not parsed.options.get("--json"):
        print(f"removed job {result['name']} and its history")
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ('job', 'add'): _cmd_job_add,
    ('job', 'list'): _cmd_job_list,
    ('job', 'show'): _cmd_job_show,
    ('job', 'enable'): _cmd_job_enable,
    ('job', 'disable'): _cmd_job_disable,
    ('job', 'run-now'): _cmd_job_run_now,
    ('job', 'history'): _cmd_job_history,
    ('job', 'remove'): _cmd_job_remove,
}
