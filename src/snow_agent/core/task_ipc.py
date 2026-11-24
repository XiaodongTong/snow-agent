"""Task-local IPC: the worker's report/commit endpoint and its clients.

The worker listens on a unix socket inside the task directory; the agent
environment receives the socket path plus a per-attempt token via
``SNOW_TASK_*`` variables. The token authorizes exactly one task, attempt
and stage; it never appears in argv, prompts or logs. Same-user access is
what the socket permissions enforce - this constrains mistakes, not
malicious same-user programs.
"""

from __future__ import annotations

import hmac
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

from . import task_contract, task_delivery, task_git
from .errors import SnowError
from .task_store import TaskStore, sha256_hex

_MAX_REQUEST_BYTES = 512 * 1024

_REPORT_STAGE_OF_ATTEMPT = {"implement": "implemented", "commit": "committed"}


def _recv_json_line(conn: socket.socket, limit: int) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise SnowError("ipc_request_too_large", "The IPC request exceeds its size limit.")
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    raw = b"".join(chunks).strip()
    if not raw:
        raise SnowError("ipc_request_invalid", "The IPC request was empty.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError("ipc_request_invalid", "The IPC request is not valid JSON.") from err
    if not isinstance(data, dict):
        raise SnowError("ipc_request_invalid", "The IPC request must be a JSON object.")
    return data


def _send_json_line(conn: socket.socket, payload: dict[str, Any]) -> None:
    conn.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")


class TaskIpcServer:
    """One task's IPC endpoint; requests are answered by ``handler``."""

    def __init__(self, socket_path: Path, handler) -> None:
        self._path = socket_path
        self._handler = handler
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._server: socket.socket | None = None

    def start(self) -> None:
        if len(str(self._path).encode()) >= 104:
            raise SnowError(
                "ipc_socket_path_too_long",
                "The task socket path exceeds the unix socket limit.",
                next_steps=("Move the snow-agent config directory to a shorter path.",),
            )
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._path.exists():
            self._path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self._path))
        os.chmod(self._path, 0o600)
        server.listen(4)
        server.settimeout(0.5)
        self._server = server
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._server is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                try:
                    request = _recv_json_line(conn, _MAX_REQUEST_BYTES)
                    response = self._handler(request)
                except SnowError as err:
                    response = {"ok": False, "error": err.to_dict()}
                except Exception as err:  # noqa: BLE001 - IPC must answer, never die
                    response = {
                        "ok": False,
                        "error": {
                            "code": "ipc_internal_error",
                            "message": str(err)[:500],
                            "next_steps": [],
                        },
                    }
                _send_json_line(conn, response)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        try:
            self._path.unlink()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=5)


# ---- request handling ---------------------------------------------------------


def _check_token(attempt: dict[str, Any], token: str) -> None:
    digest = attempt.get("report_token_digest")
    if not digest or not token:
        raise SnowError(
            "stale_attempt", "This round has no report authorization; ask Snow to resume."
        )
    if not hmac.compare_digest(sha256_hex(token.encode("utf-8")), digest):
        raise SnowError(
            "stale_attempt",
            "The report token does not match the current execution round.",
            next_steps=("Run the report from the current round's task environment.",),
        )


def _inside(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def load_accepted_snapshots(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    report = store.latest_report(task_id, "implemented")
    step = store.latest_step(task_id, kind="implementation_accepted")
    if step is not None and report is not None and (
        step["detail"].get("evidence_sha256") == report["evidence_sha256"]
    ):
        return step["detail"]["snapshots"]
    # Existing tasks that already completed the previous workflow's check
    # retain their persisted Git authorization without rewriting old rows.
    legacy = store.latest_step(task_id, kind="validated")
    if legacy is not None:
        return legacy["detail"]["snapshots"]
    raise SnowError(
        "commit_not_authorized", "No accepted implementation snapshot exists.",
        next_steps=("Complete and report the implementation before the commit stage.",),
    )


def implementation_ready(store: TaskStore, task_id: str) -> bool:
    try:
        load_accepted_snapshots(store, task_id)
        return True
    except SnowError:
        return False


def _check_repo_boundaries(store: TaskStore, task: dict[str, Any]) -> list[dict[str, Any]]:
    repos = store.repos_for(task["task_id"])
    discovered = task_git.discover_repos(Path(task["project_key"]))
    if {r.repo_path for r in discovered} != {r["repo_path"] for r in repos}:
        raise SnowError(
            "repository_set_changed", "The project repository set changed during implementation.",
            next_steps=("Restore the original repository set before reporting.",),
        )
    healed_repos: list[dict[str, Any]] = []
    needs_rewrite = False
    for repo in repos:
        healed = task_git.heal_common_dir(repo)
        if healed["common_dir"] != repo["common_dir"]:
            needs_rewrite = True
        current = task_git.repo_identity(Path(healed["repo_path"]))
        if current != (healed["git_dir"], healed["common_dir"]) or (
            task_git._current_branch(Path(healed["repo_path"])) != healed["baseline_branch"]
        ):
            raise SnowError(
                "commit_precondition_failed", "Repository identity or branch changed.",
                next_steps=("Restore the original repository and branch before reporting.",),
            )
        healed_repos.append(healed)
    if needs_rewrite:
        store.freeze_repos(
            task["task_id"],
            [
                {
                    "repo_path": repo["repo_path"],
                    "git_dir": repo["git_dir"],
                    "common_dir": repo["common_dir"],
                    "baseline_head": repo["baseline_head"],
                    "baseline_branch": repo["baseline_branch"],
                }
                for repo in healed_repos
            ],
        )
    return healed_repos


def _check_workspace_baselines(
    store: TaskStore, task: dict[str, Any],
) -> dict[str, task_git.RepoSnapshot]:
    repos = _check_repo_boundaries(store, task)
    snapshots = {
        repo["repo_path"]: task_git.snapshot_repo(Path(repo["repo_path"])) for repo in repos
    }
    for repo in repos:
        if snapshots[repo["repo_path"]].head != repo["baseline_head"]:
            raise SnowError(
                "commit_precondition_failed", "HEAD changed during implementation.",
                next_steps=("Do not run git commit; inspect the moved HEAD before retrying.",),
            )
    return snapshots


def check_commit_workspaces(store: TaskStore, task_id: str) -> None:
    """Check all repositories, including completed and unchanged ones."""
    task = store.get_task(task_id)
    task_delivery.enforce_ignored_repo_bounds(store, task)
    _check_repo_boundaries(store, task)
    snapshots = load_accepted_snapshots(store, task_id)
    recorded = {
        step["detail"]["repo"]: step["detail"]
        for step in store.steps_for(task_id, kind="commit_done")
    }
    repos = {r["repo_path"]: r for r in store.repos_for(task_id)}
    for snapshot in snapshots:
        path = Path(snapshot["repo_path"])
        repo = repos[snapshot["repo_path"]]
        done = recorded.get(snapshot["repo_path"])
        if done or not snapshot["changes"]:
            task_git.finalize_repo_check(
                path, baseline_head=repo["baseline_head"],
                recorded_head=done["head"] if done else None,
                recorded_parent=done["parent"] if done else None,
                candidate_tree=snapshot["candidate_tree"] if done else None,
            )
        else:
            task_git.controlled_commit(
                path, expected_head=snapshot["head"],
                expected_candidate_tree=snapshot["candidate_tree"],
                expected_changes=snapshot["changes"],
                message_path=store.evidence_dir(task_id) / "message.txt", commit_label=task_id,
            )


def _commit_report(store: TaskStore, task_id: str, attempt_id: str, message: str) -> None:
    # Recover a commit made immediately before a worker crash, before deciding
    # which repositories still need committing. Intent matching is idempotent.
    for record in task_git.recover_commit_intents(store, task_id):
        store.add_step(task_id, "commit", "commit_done", record)
    check_commit_workspaces(store, task_id)
    message_path = store.evidence_dir(task_id) / f"{attempt_id}-commit-message.txt"
    message_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    message_path.write_text(message, encoding="utf-8")
    os.chmod(message_path, 0o600)
    done = {
        step["detail"]["repo"] for step in store.steps_for(task_id, kind="commit_done")
    }
    no_change = {
        step["detail"]["repo"] for step in store.steps_for(task_id, kind="no_change")
    }
    for snapshot in load_accepted_snapshots(store, task_id):
        # Cancellation can arrive while hooks in a previous repo are running.
        if store.get_task(task_id).get("cancel_requested"):
            raise SnowError("invalid_stage", "The task is being cancelled.")
        repo = snapshot["repo_path"]
        if repo in done:
            continue
        if not snapshot["changes"]:
            if repo not in no_change:
                store.add_step(task_id, "commit", "no_change", {
                    "repo": repo, "baseline": snapshot["head"],
                })
            continue
        intent = task_git.controlled_commit(
            Path(repo), expected_head=snapshot["head"],
            expected_candidate_tree=snapshot["candidate_tree"],
            expected_changes=snapshot["changes"], message_path=message_path, commit_label=task_id,
        )
        store.add_step(task_id, "commit", "commit_intent", intent)
        record = task_git.execute_commit(Path(repo), intent, message_path)
        store.add_step(task_id, "commit", "commit_done", record)
    check_commit_workspaces(store, task_id)


def handle_report(store: TaskStore, request: dict[str, Any]) -> dict[str, Any]:
    """Validate and perform the stage action before issuing a durable receipt."""
    task_id = request.get("task_id")
    attempt_id = request.get("attempt_id")
    stage = request.get("stage")
    evidence = request.get("evidence_file")
    if not isinstance(task_id, str) or not isinstance(attempt_id, str):
        raise SnowError("ipc_request_invalid", "report needs task_id and attempt_id.")
    if stage not in _REPORT_STAGE_OF_ATTEMPT.values():
        raise SnowError("invalid_stage", "Use --stage implemented or --stage committed.")
    task = store.get_task(task_id)
    attempt = store.get_attempt(attempt_id)
    _check_token(attempt, request.get("token", ""))
    if attempt["task_id"] != task_id or attempt["state"] != "active":
        raise SnowError("stale_attempt", "The execution round is no longer active.")
    if (task["state"] != "running" or task.get("cancel_requested") or
            task["stage"] != attempt["stage"] or
            _REPORT_STAGE_OF_ATTEMPT.get(attempt["stage"]) != stage):
        raise SnowError(
            "invalid_stage", "This report does not match the running task stage.",
            next_steps=("Check 'snow-agent task show TASK_ID' and report the current stage.",),
        )
    task_dir = store.task_dir(task_id)
    if not isinstance(evidence, str) or not evidence or not _inside(Path(evidence), task_dir):
        raise SnowError(
            "invalid_evidence", "The evidence file must exist inside $SNOW_TASK_DIR.",
            next_steps=(task_contract.REPORT_HELP,),
        )
    # Parse exactly the bytes later persisted, so edits during validation cannot
    # replace the accepted evidence with a different payload.
    data = task_contract.read_evidence_file(Path(evidence))
    try:
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError) as err:
        raise SnowError(
            "invalid_evidence", "Evidence must use valid Unicode and finite JSON numbers.",
            next_steps=(task_contract.REPORT_HELP,),
        ) from err
    digest = sha256_hex(raw)
    previous = store.report_for(task_id, attempt_id, stage)
    if previous is not None:
        if previous["evidence_sha256"] != digest:
            raise SnowError(
                "report_conflict", "A different report was already accepted in this round.",
                next_steps=("Reuse the accepted evidence; conflicting content needs a new round.",),
            )
        return _receipt(previous)
    input_path = Path(task["input_path"])
    try:
        input_digest = sha256_hex(input_path.read_bytes())
    except OSError as err:
        raise SnowError(
            "invalid_evidence", "The original plan snapshot cannot be read.",
            next_steps=("Restore the original plan snapshot before reporting.",),
        ) from err
    if input_digest != task["input_sha256"]:
        raise SnowError(
            "invalid_evidence", "The original plan snapshot was modified.",
            next_steps=("Restore the original plan snapshot before reporting.",),
        )
    if stage == "implemented":
        task_delivery.enforce_ignored_repo_bounds(store, task)
        snapshots = _check_workspace_baselines(store, task)
        task_contract.validate_implemented_evidence(data, snapshots=snapshots)
        store.add_step(task_id, "implement", "implementation_accepted", {
            "evidence_sha256": digest,
            "snapshots": [snapshot.to_dict() for snapshot in snapshots.values()],
        })
    else:
        message = task_contract.validate_committed_evidence(data)
        _commit_report(store, task_id, attempt_id, message)
    evidence_store = store.evidence_dir(task_id)
    evidence_store.mkdir(parents=True, exist_ok=True, mode=0o700)
    persisted = evidence_store / f"{attempt_id}-{stage}-{digest}.json"
    tmp = persisted.with_suffix(".tmp")
    with open(tmp, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, persisted)
    os.chmod(persisted, 0o600)
    report, _ = store.record_report(
        task_id=task_id, attempt_id=attempt_id, stage=stage,
        evidence_sha256=digest, evidence_path=str(persisted),
    )
    return _receipt(report)


def _receipt(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True, "status": "accepted", "receipt_id": report["receipt_id"],
        "task_id": report["task_id"], "stage": report["stage"],
    }


def make_worker_handler(store: TaskStore):
    def handler(request: dict[str, Any]) -> dict[str, Any]:
        try:
            if request.get("op") != "report":
                raise SnowError("ipc_request_invalid", "Use 'snow-agent task report --help'.")
            return handle_report(store, request)
        except SnowError as err:
            if not err.next_steps:
                err.next_steps = (task_contract.REPORT_HELP,)
            raise
    return handler


# ---- clients ------------------------------------------------------------------


def _request(payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
    sock_path = os.environ.get("SNOW_TASK_SOCKET", "")
    if not sock_path:
        raise SnowError(
            "report_env_missing",
            "This command must run inside a delegated task environment"
            " (SNOW_TASK_SOCKET is not set).",
            next_steps=("It is invoked by the agent using the prompt Snow injects.",),
        )
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout_s)
    try:
        client.connect(sock_path)
        client.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        chunks: list[bytes] = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    except (TimeoutError, OSError) as err:
        raise SnowError(
            "task_ipc_unreachable",
            f"The task IPC endpoint is unreachable: {err}",
            next_steps=(
                "The execution round may have ended; check the task state with"
                " 'snow-agent task show'.",
            ),
        ) from err
    finally:
        client.close()
    try:
        response = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "task_ipc_unreachable", "The task IPC response was malformed."
        ) from err
    if not isinstance(response, dict):
        raise SnowError("task_ipc_unreachable", "The task IPC response was malformed.")
    if not response.get("ok"):
        error = response.get("error") or {}
        raise SnowError(
            error.get("code", "task_ipc_unreachable"),
            error.get("message", "The task IPC request failed."),
            next_steps=tuple(error.get("next_steps") or ()),
            details=error.get("details") or {},
        )
    return response


def client_report(task_id: str, stage: str, evidence_file: str) -> dict[str, Any]:
    """Send one stage report from inside the task environment."""
    return _request(
        {
            "op": "report",
            "token": os.environ.get("SNOW_REPORT_TOKEN", ""),
            "task_id": task_id,
            "attempt_id": os.environ.get("SNOW_ATTEMPT_ID", ""),
            "stage": stage,
            "evidence_file": evidence_file,
        },
        timeout_s=600.0,
    )
