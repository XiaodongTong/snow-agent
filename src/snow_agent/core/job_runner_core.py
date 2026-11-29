"""One automation job run: deterministic collect → filter → action.

The runner is a pure orchestrator: collectors execute locally through the
execution core, the deterministic filter decides on their output, and the
follow-up action runs only on a match. ``delegate`` actions enter the
standard delegation queue as an ordinary caller (idempotency key
``job-<name>-<run_id>``), so they can never collide with the daemon's
own scheduling.
"""

from __future__ import annotations

import json
import os
from typing import Any

from .errors import SnowError
from .job_filter import evaluate_filter
from .models import ExecutionRequest, validate_target_argv

#: stdout kept for rule matching (oversized output is truncated + flagged).
COLLECTOR_MATCH_BYTES = 256 * 1024
#: Collector summary written to the run row (non-sensitive digest).
COLLECTOR_SUMMARY_BYTES = 1024
#: Collector output appended to an agent/delegate prompt without a placeholder.
PROMPT_APPEND_BYTES = 16 * 1024

_JOB_ENV_KEYS = ("SNOW_JOB_NAME", "SNOW_JOB_RUN_ID", "SNOW_JOB_TRIGGER")


def execute_job_run(
    store: Any,
    job: dict[str, Any],
    run_id: str,
    *,
    trigger: str = "schedule",
) -> dict[str, Any]:
    """Run one closed loop and persist the outcome through ``store``."""
    collector = _collector_outcome(job["collector"], job["name"], run_id, trigger)
    exited = collector["exited"]
    exit_code = collector["exit_code"]
    matched, reason = evaluate_filter(
        job["filter"], exited=exited, exit_code=exit_code, stdout=collector["stdout"]
    )
    fields: dict[str, Any] = {
        "collector_exit_code": exit_code,
        "collector_summary": collector["summary"],
        "filter_matched": matched,
        "filter_reason": reason,
    }
    if not matched:
        if collector["timed_out"] or not exited:
            state = "timed_out" if collector["timed_out"] else "failed"
            fields["state"] = state
            fields["error_code"] = collector["error_code"] or "collector_failed"
            fields["error_message"] = collector["error_message"]
        elif reason == "collector_exit_mismatch":
            # A collector that exits outside expect_exit_codes is a broken
            # probe, not a quiet non-match: surface it as a failed collection.
            fields["state"] = "failed"
            fields["error_code"] = "collector_exit_mismatch"
            fields["error_message"] = (
                f"The collector exited {exit_code}, outside"
                f" {job['filter'].get('expect_exit_codes')}."
            )
        else:
            fields["state"] = "filtered"
        store.finish_run(run_id, job_name=job["name"], **fields)
        return fields
    outcome = _run_action(job, run_id, trigger, collector)
    fields.update(outcome)
    store.finish_run(run_id, job_name=job["name"], **fields)
    return fields


# ---- collector -----------------------------------------------------------------


def _collector_outcome(
    spec: dict[str, Any], job_name: str, run_id: str, trigger: str
) -> dict[str, Any]:
    from .execution import execute
    from .services import resolve_command

    kind = spec.get("kind")
    timeout_s = spec.get("timeout_s", 60.0)
    try:
        if kind == "command":
            cmd = resolve_command(spec["name"])
            argv: tuple[str, ...] = (cmd.bin, *(spec.get("args") or ()))
            cwd = cmd.cwd
        elif kind == "exec":
            argv = tuple(spec.get("argv") or ())
            validate_target_argv(argv)
            cwd = spec.get("cwd")
        else:
            raise SnowError(
                "invalid_job_spec",
                f"Unknown collector kind {kind!r}; expected 'command' or 'exec'.",
            )
        stdin = b"" if spec.get("stdin") is None else spec["stdin"]
        with _job_env(job_name, run_id, trigger):
            result = execute(
                ExecutionRequest(host="local", argv=argv, cwd=cwd, stdin=stdin, timeout=timeout_s),
                capture=True,
            )
    except SnowError as err:
        return _collector_error(job_name, err)
    exited = result.execution == "finished"
    stdout = _cap(result.stdout, COLLECTOR_MATCH_BYTES)
    stderr = _cap(result.stderr, COLLECTOR_MATCH_BYTES)
    return {
        "exited": exited,
        "exit_code": result.exit_code if exited else None,
        "timed_out": bool(result.error and result.error.get("code") == "timeout"),
        "stdout": stdout,
        "stderr": stderr,
        "truncated": result.stdout_truncated or len(result.stdout) > len(stdout),
        "summary": _summary(stdout, stderr),
        "error_code": (result.error or {}).get("code") if result.error else None,
        "error_message": (result.error or {}).get("message") if result.error else None,
    }


def _collector_error(job_name: str, err: SnowError) -> dict[str, Any]:
    return {
        "exited": False,
        "exit_code": None,
        "timed_out": err.code == "timeout",
        "stdout": "",
        "stderr": "",
        "truncated": False,
        "summary": "",
        "error_code": err.code,
        "error_message": err.message,
    }


def _cap(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    clipped = encoded[:limit]
    return clipped.decode("utf-8", errors="ignore")


def _summary(stdout: str, stderr: str) -> str:
    digest = stdout.strip() or stderr.strip()
    return _cap(digest, COLLECTOR_SUMMARY_BYTES)


def _job_env(job_name: str, run_id: str, trigger: str):
    """Expose read-only job metadata to collector / action processes."""
    import contextlib

    @contextlib.contextmanager
    def ctx():
        saved = {key: os.environ.get(key) for key in _JOB_ENV_KEYS}
        try:
            os.environ["SNOW_JOB_NAME"] = job_name
            os.environ["SNOW_JOB_RUN_ID"] = run_id
            os.environ["SNOW_JOB_TRIGGER"] = trigger
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    return ctx()


# ---- actions ---------------------------------------------------------------------


def _run_action(
    job: dict[str, Any], run_id: str, trigger: str, collector: dict[str, Any]
) -> dict[str, Any]:
    action = job["action"]
    kind = action.get("kind")
    fields: dict[str, Any] = {"action_kind": kind}
    try:
        if kind == "command":
            fields["action_result"] = _action_command(action, job, run_id, trigger, collector)
        elif kind == "exec":
            fields["action_result"] = _action_exec(action, job, run_id, trigger, collector)
        elif kind == "agent":
            fields["action_result"] = _action_agent(action, collector)
        elif kind == "delegate":
            fields["action_result"] = _action_delegate(action, job, run_id, collector)
        else:
            fields["state"] = "failed"
            fields["error_code"] = "invalid_job_spec"
            fields["error_message"] = f"Unknown action kind {kind!r}."
            return fields
    except SnowError as err:
        fields["state"] = "failed"
        fields["error_code"] = err.code
        fields["error_message"] = err.message
        return fields
    fields["state"] = "completed"
    return fields


def _stdin_for(action: dict[str, Any], collector: dict[str, Any]) -> bytes | None:
    """Collector stdout as stdin (default on); ``pass_collector_stdin: false`` opts out."""
    if action.get("pass_collector_stdin", True) is False:
        return None
    return collector["stdout"].encode("utf-8")


def _action_command(
    action: dict[str, Any],
    job: dict[str, Any],
    run_id: str,
    trigger: str,
    collector: dict[str, Any],
) -> dict[str, Any]:
    from .execution import execute
    from .services import resolve_command

    cmd = resolve_command(action["name"])
    argv = (cmd.bin, *(action.get("args") or ()))
    with _job_env(job["name"], run_id, trigger):
        result = execute(
            ExecutionRequest(
                host="local",
                argv=argv,
                cwd=action.get("cwd") or cmd.cwd,
                stdin=_stdin_for(action, collector),
                timeout=action.get("timeout_s", 60.0),
            ),
            capture=True,
        )
    return {
        "exit_code": result.exit_code,
        "status": result.status,
        "error": result.error,
    }


def _action_exec(
    action: dict[str, Any],
    job: dict[str, Any],
    run_id: str,
    trigger: str,
    collector: dict[str, Any],
) -> dict[str, Any]:
    from .execution import execute

    argv = tuple(action.get("argv") or ())
    validate_target_argv(argv)
    with _job_env(job["name"], run_id, trigger):
        result = execute(
            ExecutionRequest(
                host="local",
                argv=argv,
                cwd=action.get("cwd"),
                stdin=_stdin_for(action, collector),
                timeout=action.get("timeout_s", 60.0),
            ),
            capture=True,
        )
    return {
        "exit_code": result.exit_code,
        "status": result.status,
        "error": result.error,
    }


def _action_agent(action: dict[str, Any], collector: dict[str, Any]) -> dict[str, Any]:
    from .services import agent_run_task

    task = render_task_template(action.get("task_template") or "", collector["stdout"])
    result = agent_run_task(
        task=task,
        config_path=action.get("config_path"),
        model_id=action.get("model"),
        cwd=action.get("cwd"),
    )
    usage = result.get("usage") or {}
    return {
        "model": result.get("model"),
        "files": len(result.get("files") or []),
        "session_id": result.get("session_id"),
        "provider_reported": usage.get("provider_reported"),
        "total_tokens": usage.get("total_tokens"),
        "context_percent": usage.get("context_percent"),
    }


def _action_delegate(
    action: dict[str, Any], job: dict[str, Any], run_id: str, collector: dict[str, Any]
) -> dict[str, Any]:
    from .services import submit_delegation

    task = render_task_template(action.get("task_template") or "", collector["stdout"])
    result = submit_delegation(
        host=action.get("host") or "local",
        cwd=action["cwd"],
        agent=action["agent"],
        workflow=action.get("workflow"),
        title=action.get("title") or f"job: {job['name']}",
        task=task,
        provider=action.get("provider"),
        model=action.get("model"),
        reasoning=action.get("reasoning"),
        fast=bool(action.get("fast")),
        deliver_from=action.get("deliver_from"),
        idempotency_key=f"job-{job['name']}-{run_id}",
    )
    return {
        "task_id": result.get("task_id"),
        "state": result.get("state"),
        "host": action.get("host") or "local",
    }


def render_task_template(template: str, collector_stdout: str) -> str:
    """Render ``{{collector_stdout}}``; without the placeholder, append a tail block."""
    if "{{collector_stdout}}" in template:
        return template.replace("{{collector_stdout}}", collector_stdout)
    if not collector_stdout.strip():
        return template
    tail = _cap(collector_stdout.strip(), PROMPT_APPEND_BYTES)
    return f"{template.rstrip()}\n\n--- collector output ---\n{tail}\n"


def action_result_summary(fields: dict[str, Any]) -> str:
    """A one-line, credential-free digest for logs."""
    kind = fields.get("action_kind")
    result = fields.get("action_result") or {}
    if kind == "delegate":
        return f"delegate task {result.get('task_id')} ({result.get('state')})"
    if kind == "agent":
        return f"agent session {result.get('session_id')}"
    return f"{kind} exit {result.get('exit_code')}"


def _loads(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None
