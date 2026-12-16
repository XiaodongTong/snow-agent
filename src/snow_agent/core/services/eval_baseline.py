"""Run the fixed task set and persist one checklist record.

Each repeat is a new temporary git repository and a new ``agent run``.
The process wall clock is measured here. In-process spans come back on
the JSON envelope; saved-step sums prefer the session export.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from ..errors import SnowError
from ..eval_baseline import (
    DEFAULT_REPEATS,
    DEFAULT_TIMEOUT_SECONDS,
    SCHEMA_VERSION,
    apply_score,
    build_run,
    compare_records,
    load_task_set,
    manifest,
)

Execute = Callable[..., dict[str, Any]]


def snow_revision(repo: Path | None = None) -> str | None:
    root = repo or Path(__file__).resolve().parents[4]
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    revision = completed.stdout.strip()
    return revision or None


def default_execute(
    argv: list[str],
    *,
    cwd: str,
    stdin: str | None,
    timeout: float,
) -> dict[str, Any]:
    """Run one process group and kill it when ``timeout`` elapses."""
    start = time.monotonic()
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(stdin or "", timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        code = proc.returncode
    return {
        "exit_code": code,
        "timed_out": timed_out,
        "stdout": stdout or "",
        "stderr": stderr or "",
        "wall_ms": int((time.monotonic() - start) * 1000),
    }


def _json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _session_id(envelope: dict[str, Any] | None) -> str | None:
    if not isinstance(envelope, dict):
        return None
    if isinstance(envelope.get("session_id"), str):
        return envelope["session_id"]
    error = envelope.get("error")
    details = error.get("details") if isinstance(error, dict) else None
    session_id = details.get("session_id") if isinstance(details, dict) else None
    return session_id if isinstance(session_id, str) else None


def _reply(envelope: dict[str, Any] | None) -> str:
    if isinstance(envelope, dict) and isinstance(envelope.get("reply"), str):
        return envelope["reply"]
    return ""


def _agent_argv(
    *,
    model_id: str,
    thinking: str,
    config_path: str | None,
    cwd: str,
) -> list[str]:
    argv = [
        sys.executable, "-m", "snow_agent", "agent", "run",
        "--model", model_id,
        "--reasoning", thinking,
        "--cwd", cwd,
        "--task-stdin",
        "--json",
    ]
    if config_path:
        argv.extend(["--config", config_path])
    return argv


def _init_repo(workspace: Path) -> None:
    base = ["git", "-c", "user.name=snow-eval", "-c", "user.email=eval@snow-agent.local"]
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True, capture_output=True)
    subprocess.run([*base, "add", "-A"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(
        [*base, "commit", "-q", "-m", "snapshot"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )


def _run_accept(script: Path, workspace: Path, reply: str) -> dict[str, Any]:
    handle, name = tempfile.mkstemp(prefix="snow-eval-reply-", suffix=".txt")
    os.close(handle)
    reply_file = Path(name)
    reply_file.write_text(reply, encoding="utf-8")
    env = os.environ.copy()
    env["SNOW_EVAL_REPLY_FILE"] = str(reply_file)
    try:
        completed = subprocess.run(
            [sys.executable, str(script)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        reply_file.unlink(missing_ok=True)
    return {
        "passed": completed.returncode == 0,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


def eval_apply_score(record: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return apply_score(record, **kwargs)


def eval_compare_records(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return compare_records(left, right)


def run_checklist(
    *,
    model_id: str,
    thinking: str,
    config_path: str | None = None,
    tasks_root: str | Path | None = None,
    repeats: int = DEFAULT_REPEATS,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    output: str | Path,
    execute: Execute | None = None,
    revision: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Copy each snapshot, run ``agent run`` Auto, then the external check."""
    if not model_id or not thinking:
        raise SnowError(
            "invalid_arguments",
            "eval run requires an explicit model id and thinking level.",
            next_steps=("Pass --model ID and --reasoning LEVEL. Do not rely on a saved default.",),
        )
    if repeats < 1:
        raise SnowError(
            "invalid_option_value",
            "The repeat count must be at least 1.",
            next_steps=("Pass --repeats 3.",),
        )
    root = Path(tasks_root) if tasks_root else Path(__file__).resolve().parents[4] / "eval" / "tasks"
    task_set = load_task_set(root)
    runner = execute or default_execute
    runs = []
    for task in task_set["tasks"]:
        for repeat in range(1, repeats + 1):
            runs.append(_one_run(
                task, repeat, model_id, thinking, config_path, timeout_seconds, runner,
            ))
    record = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "manifest": manifest(
            task_set_hash=task_set["hash"],
            model_id=model_id,
            thinking=thinking,
            repeats=repeats,
            timeout_seconds=timeout_seconds,
        ),
        "snow_revision": revision if revision is not None else snow_revision(),
        "runs": runs,
    }
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    record["output"] = str(destination)
    return record


def _one_run(
    task: dict[str, Any],
    repeat: int,
    model_id: str,
    thinking: str,
    config_path: str | None,
    timeout_seconds: int,
    execute: Execute,
) -> dict[str, Any]:
    workspace = Path(tempfile.mkdtemp(prefix=f"snow-eval-{task['id']}-"))
    try:
        shutil.copytree(task["snapshot"], workspace, dirs_exist_ok=True)
        _init_repo(workspace)
        argv = _agent_argv(
            model_id=model_id,
            thinking=thinking,
            config_path=config_path,
            cwd=str(workspace),
        )
        completed = execute(
            argv, cwd=str(workspace), stdin=task["task_text"], timeout=timeout_seconds,
        )
        envelope = _json_object(completed.get("stdout") or "")
        session_id = _session_id(envelope)
        export = None
        export_error = None
        if session_id and not completed.get("timed_out"):
            show = execute(
                [
                    sys.executable, "-m", "snow_agent", "agent", "sessions", "show",
                    session_id, "--messages", "--json",
                ],
                cwd=str(workspace),
                stdin=None,
                timeout=60,
            )
            export = _json_object(show.get("stdout") or "")
            if export is None:
                export_error = (show.get("stderr") or show.get("stdout") or "session export failed")[:500]
        check = {"passed": False, "exit_code": None, "stdout": "", "stderr": ""}
        if not completed.get("timed_out"):
            check = _run_accept(task["accept"], workspace, _reply(envelope))
        return build_run(
            task_id=task["id"],
            kind=task.get("kind"),
            repeat=repeat,
            snapshot_hash=task["snapshot_hash"],
            session_id=session_id,
            exit_code=completed.get("exit_code"),
            timed_out=bool(completed.get("timed_out")),
            wall_ms=int(completed.get("wall_ms") or 0),
            envelope=envelope,
            session_export=export,
            session_export_error=export_error,
            answer_file=task.get("answer_file"),
            check=check,
        )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
