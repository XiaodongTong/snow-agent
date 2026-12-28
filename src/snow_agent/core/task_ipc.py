"""Task reports: a local store path, plus the worker's optional unix socket.

Knowing the task id is enough to report from any local shell. ``SNOW_TASK_SOCKET``
is not required. When that variable is set and the caller passes an evidence
file for ``implemented`` or ``committed``, the report still goes through the
worker's socket so the in-round token check and synchronous commit stay as
they are. Same-user access is the trust boundary; there is no extra signature.
"""

from __future__ import annotations

import errno
import hmac
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from . import platform_ipc as ipc
from . import task_addenda, task_checkpoint, task_contract, task_git, task_socket
from .errors import SnowError
from .task_policy import is_free_workflow
from .task_store import TERMINAL_STATES, TaskStore, sha256_hex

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

    def __init__(self, socket_path: Path, handler, *, config_dir: Path | None = None) -> None:
        self.path = socket_path
        self._config_dir = config_dir
        self._handler = handler
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._server: socket.socket | None = None

    def start(self) -> None:
        task_socket.prepare(self.path, self._config_dir)
        try:
            server, self._auth = ipc.listen_sync(self.path)
        except OSError as err:
            if err.errno == errno.ENAMETOOLONG or "AF_UNIX path too long" in str(err):
                raise task_socket.path_error(self.path, self._config_dir) from err
            raise
        self._server = server
        try:
            fs.chmod_private(self.path, 0o600)
            server.settimeout(0.5)
            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()
        except BaseException:
            server.close()
            task_socket.cleanup(self.path)
            raise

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
                    if not ipc.authenticate_sync(conn, self._auth):
                        continue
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
            task_socket.cleanup(self.path)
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
        report = store.latest_report(task_id, "implemented")
        return not task_addenda.pending(store, task_id, report and report["attempt_id"])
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
    return {
        repo["repo_path"]: task_git.snapshot_repo(Path(repo["repo_path"])) for repo in repos
    }


def check_commit_workspaces(store: TaskStore, task_id: str) -> None:
    """Check all repositories, including completed and unchanged ones."""
    task = store.get_task(task_id)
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
    fs.chmod_private(message_path, 0o600)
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


def handle_report(
    store: TaskStore, request: dict[str, Any], *, require_token: bool = True,
) -> dict[str, Any]:
    """Validate and perform the stage action before issuing a durable receipt.

    ``require_token`` is false for a local evidence report that already named
    the task. The socket path keeps the per-round token check.
    """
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
    if require_token:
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
    if stage == "implemented":
        task_addenda.require_applied(store, task_id, attempt_id)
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
        snapshots = _check_workspace_baselines(store, task)
        task_contract.validate_implemented_evidence(data, snapshots=snapshots)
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
    fs.chmod_private(persisted, 0o600)
    if stage == "implemented":
        return _record_implementation(
            store, task_id, attempt_id, digest, str(persisted), snapshots, require_active=True,
        )
    report, _ = store.record_report(
        task_id=task_id, attempt_id=attempt_id, stage=stage,
        evidence_sha256=digest, evidence_path=str(persisted),
    )
    return _receipt(report)


def _record_implementation(
    store: TaskStore, task_id: str, attempt_id: str, digest: str, path: str,
    snapshots: dict[str, task_git.RepoSnapshot], *, require_active: bool,
) -> dict[str, Any]:
    # Keep Git and file I/O outside the writer. Revalidate the binding and
    # publish the receipt and authorization together, serialized with append.
    with store.transaction() as tx:
        attempt = tx.get_attempt(attempt_id)
        if require_active and attempt["state"] != "active":
            raise SnowError("stale_attempt", "The execution round is no longer active.")
        if tx.latest_step(task_id, "addendum") and (
            attempt["state"] == "aborted"
            or task_addenda.latest_attempt_id(tx.attempts_for(task_id, "implement")) != attempt_id
        ):
            raise SnowError("stale_attempt", "The execution round was interrupted.")
        task_addenda.require_applied(tx, task_id, attempt_id)
        report, created = tx.record_report(
            task_id=task_id, attempt_id=attempt_id, stage="implemented",
            evidence_sha256=digest, evidence_path=path,
        )
        if created:
            tx.add_step(task_id, "implement", "implementation_accepted", {
                "evidence_sha256": digest,
                "snapshots": [snapshot.to_dict() for snapshot in snapshots.values()],
            })
        return _receipt(report)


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
    client = None
    try:
        client = ipc.connect_local_sync(Path(sock_path), timeout=timeout_s)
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
        if client is not None:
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


def client_report(
    task_id: str,
    stage: str,
    evidence_file: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """Record one stage report on this machine.

    An evidence file for ``implemented`` or ``committed`` still uses the
    worker socket when ``SNOW_TASK_SOCKET`` is set. Every other form writes
    the local task store directly and does not read the task environment.
    """
    evidence = evidence_file if isinstance(evidence_file, str) and evidence_file else ""
    sock = os.environ.get("SNOW_TASK_SOCKET", "")
    if sock and evidence and stage in ("implemented", "committed"):
        return _request(
            {
                "op": "report",
                "token": os.environ.get("SNOW_REPORT_TOKEN", ""),
                "task_id": task_id,
                "attempt_id": os.environ.get("SNOW_ATTEMPT_ID", ""),
                "stage": stage,
                "evidence_file": evidence,
            },
            timeout_s=600.0,
        )
    return submit_local_report(task_id, stage, evidence_file=evidence or None, summary=summary)


def submit_local_report(
    task_id: str,
    stage: str,
    *,
    evidence_file: str | None = None,
    summary: str | None = None,
    store: TaskStore | None = None,
) -> dict[str, Any]:
    """Accept a report from any local shell that knows the task id."""
    if stage not in ("done", "implemented", "committed"):
        raise SnowError(
            "invalid_stage",
            f"Stage must be done, implemented or committed, got {stage!r}.",
            next_steps=("Use --stage done, --stage implemented, or --stage committed.",),
        )
    effective = store or TaskStore()
    effective.init()
    task = effective.find_task(task_id)
    if task is None:
        raise SnowError(
            "task_not_found",
            f"Task {task_id!r} does not exist on this machine.",
            next_steps=("Run 'snow-agent task list' to see local tasks.",),
        )
    text = _clean_summary(summary)
    if not text and evidence_file:
        text = _summary_in_file(evidence_file)
    if is_free_workflow(task.get("workflow")):
        return _submit_free(effective, task, stage, text)
    return _submit_coding(effective, task, stage, text, evidence_file)


def _clean_summary(summary: str | None) -> str:
    if not isinstance(summary, str):
        return ""
    text = summary.strip()
    if "\x00" in text:
        raise SnowError(
            "invalid_evidence", "summary must be non-empty text without NUL bytes.",
        )
    return text


def _summary_in_file(path: str) -> str:
    """Read ``summary`` from an evidence file. Missing or unreadable yields ''."""
    try:
        data = task_contract.read_evidence_file(Path(path))
    except SnowError:
        return ""
    return _clean_summary(data.get("summary") if isinstance(data.get("summary"), str) else None)


def _receipt(report: dict[str, Any], *, status: str = "accepted", **extra: Any) -> dict[str, Any]:
    body = {
        "ok": True,
        "status": status,
        "receipt_id": report.get("receipt_id"),
        "task_id": report.get("task_id"),
        "stage": report.get("stage"),
    }
    body.update(extra)
    return body


def _terminal_result(store: TaskStore, task: dict[str, Any], stage: str) -> dict[str, Any]:
    previous = store.latest_report(task["task_id"], stage) or store.latest_report(
        task["task_id"], "done"
    )
    status = "already_completed" if task["state"] == "completed" else "already_terminal"
    if previous is None:
        return {
            "ok": True, "status": status, "receipt_id": None,
            "task_id": task["task_id"], "stage": stage, "state": task["state"],
        }
    return _receipt(previous, status=status, state=task["state"])


def _submit_free(
    store: TaskStore, task: dict[str, Any], stage: str, summary: str,
) -> dict[str, Any]:
    if stage == "committed":
        raise SnowError(
            "invalid_stage",
            "A free task does not commit. Report it with --stage done --summary.",
            next_steps=(
                f"snow-agent task report {task['task_id']} --stage done --summary \"...\"",
            ),
        )
    if stage not in ("done", "implemented"):
        raise SnowError("invalid_stage", "Use --stage done for a free task.")
    if not summary:
        raise SnowError(
            "invalid_evidence",
            "summary must be non-empty text.",
            next_steps=(
                f"snow-agent task report {task['task_id']} --stage done --summary \"...\"",
            ),
        )
    with store.transaction() as tx:
        return _accept_done(tx, task, summary)


def _submit_coding(
    store: TaskStore,
    task: dict[str, Any],
    stage: str,
    summary: str,
    evidence_file: str | None,
) -> dict[str, Any]:
    task_id = task["task_id"]
    if stage == "done":
        raise SnowError(
            "invalid_stage",
            "Stage done is for a free task. A coding task reports implemented.",
            next_steps=(
                f"snow-agent task report {task_id} --stage implemented --summary \"...\"",
            ),
        )
    if stage == "implemented" and summary and not evidence_file:
        return _accept_implemented_summary(store, task, summary)
    if not evidence_file:
        raise SnowError(
            "invalid_evidence",
            "Pass --summary, or --evidence-file for the coding report.",
            next_steps=(
                f"snow-agent task report {task_id} --stage implemented --summary \"...\"",
                "A committed report still uses --evidence-file with commit_message.",
            ),
        )
    return _submit_local_evidence(store, task, stage, evidence_file)


def _accept_done(store: TaskStore, task: dict[str, Any], summary: str) -> dict[str, Any]:
    """Mark a free task completed. Repeat calls stay successful."""
    task_id = task["task_id"]
    fresh = store.get_task(task_id)
    if fresh["state"] in TERMINAL_STATES:
        return _terminal_result(store, fresh, "done")
    task_addenda.require_applied(
        store, task_id, task_addenda.latest_attempt_id(store.attempts_for(task_id, "implement")),
    )
    existing = store.latest_report(task_id, "done")
    if existing is not None:
        _finish_free(store, task_id)
        return _receipt(existing, status="accepted")
    attempt = _bind_attempt(store, fresh, "implement")
    digest, path = _write_evidence(
        store, task_id, attempt["attempt_id"], "done",
        {"schema_version": task_contract.EVIDENCE_SCHEMA_VERSION, "summary": summary},
    )
    try:
        report, _created = store.record_report(
            task_id=task_id, attempt_id=attempt["attempt_id"], stage="done",
            evidence_sha256=digest, evidence_path=path,
        )
    except SnowError as err:
        if err.code != "report_conflict":
            raise
        report = store.latest_report(task_id, "done") or {}
    _finish_free(store, task_id)
    return _receipt(report, status="accepted")


def _finish_free(store: TaskStore, task_id: str) -> None:
    store.update_task(task_id, stage="finalize")
    store.mark_terminal(task_id, "completed")
    already = any(
        step["detail"].get("source") == "report"
        for step in store.steps_for(task_id, kind="completed")
    )
    if not already:
        store.add_step(
            task_id, "finalize", "completed",
            {"workflow": "free", "source": "report"},
        )


def _accept_implemented_summary(
    store: TaskStore, task: dict[str, Any], summary: str,
) -> dict[str, Any]:
    """Record a coding implementation report without the socket or extra fields.

    Snapshots are captured the same way as an evidence report, so the existing
    commit round can still commit. The task is not marked completed here.
    """
    task_id = task["task_id"]
    fresh = store.get_task(task_id)
    if fresh["state"] in TERMINAL_STATES:
        return _terminal_result(store, fresh, "implemented")
    # Bind before inspecting Git. A new round may start during validation.
    prior = store.attempts_for(task_id, "implement")
    attempt = prior[-1] if prior else None
    task_addenda.require_applied(store, task_id, attempt and attempt["attempt_id"])
    if task_checkpoint.pending(store, task_id):
        raise SnowError(
            "invalid_stage", "The saved work must be restored before implementation reporting.",
            next_steps=(f"snow-agent task resume {task_id}",),
        )
    if not store.repos_for(task_id):
        raise SnowError(
            "invalid_stage",
            "Implementation can be reported after preflight freezes the repositories.",
            next_steps=("Wait until the task is in the implement stage, then report again.",),
        )
    _assert_plan_intact(fresh)
    snapshots = _check_workspace_baselines(store, fresh)
    attempt = attempt or _bind_attempt(store, fresh, "implement")
    data = {"schema_version": task_contract.EVIDENCE_SCHEMA_VERSION, "summary": summary}
    digest, path = _write_evidence(store, task_id, attempt["attempt_id"], "implemented", data)
    receipt = _record_implementation(
        store, task_id, attempt["attempt_id"], digest, path, snapshots, require_active=False,
    )
    _maybe_continue_commit(store, fresh)
    return receipt


def _assert_plan_intact(task: dict[str, Any]) -> None:
    input_path = Path(task["input_path"])
    try:
        digest = sha256_hex(input_path.read_bytes())
    except OSError as err:
        raise SnowError(
            "invalid_evidence", "The original plan snapshot cannot be read.",
            next_steps=("Restore the original plan snapshot before reporting.",),
        ) from err
    if digest != task["input_sha256"]:
        raise SnowError(
            "invalid_evidence", "The original plan snapshot was modified.",
            next_steps=("Restore the original plan snapshot before reporting.",),
        )


def _bind_attempt(store: TaskStore, task: dict[str, Any], attempt_stage: str) -> dict[str, Any]:
    active = store.active_attempt(task["task_id"], attempt_stage)
    if active is not None:
        return active
    prior = store.attempts_for(task["task_id"], attempt_stage)
    if prior:
        return prior[-1]
    return store.create_attempt(task["task_id"], attempt_stage, "start")


def _write_evidence(
    store: TaskStore, task_id: str, attempt_id: str, stage: str, data: dict[str, Any],
) -> tuple[str, str]:
    try:
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError) as err:
        raise SnowError(
            "invalid_evidence", "Evidence must use valid Unicode and finite JSON numbers.",
        ) from err
    if len(raw) > task_contract.MAX_EVIDENCE_BYTES:
        raise SnowError(
            "invalid_evidence",
            f"The evidence exceeds {task_contract.MAX_EVIDENCE_BYTES} bytes.",
        )
    digest = sha256_hex(raw)
    evidence_store = store.evidence_dir(task_id)
    evidence_store.mkdir(parents=True, exist_ok=True, mode=0o700)
    persisted = evidence_store / f"{attempt_id}-{stage}-{digest}.json"
    tmp = persisted.with_suffix(".tmp")
    with open(tmp, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, persisted)
    fs.chmod_private(persisted, 0o600)
    return digest, str(persisted)


def _agent_still_alive(store: TaskStore, task: dict[str, Any]) -> bool:
    """True when the task's agent process or recorded process group is alive."""
    from .task_stop import _blocked_pgid
    from .util import group_alive, process_alive, process_start_time

    active = store.active_attempt(task["task_id"], task["stage"])
    if active is not None:
        pid = active.get("agent_pid")
        if pid and (
            process_alive(pid, active.get("agent_started_at"))
            or (process_start_time(pid) is None and group_alive(int(pid)))
        ):
            return True
    pgid = _blocked_pgid(task)
    return pgid is not None and group_alive(pgid)


def _maybe_continue_commit(store: TaskStore, task: dict[str, Any]) -> None:
    """Requeue a parked coding task into the existing commit round.

    A running worker is left alone: it observes the stored report and commits
    after the agent exits. A live agent process is not raced.
    """
    fresh = store.get_task(task["task_id"])
    if fresh["state"] not in ("blocked", "paused", "unknown", "failed"):
        return
    if _agent_still_alive(store, fresh):
        return
    store.requeue_task(fresh["task_id"], stage="commit", tail=True)


def _submit_local_evidence(
    store: TaskStore, task: dict[str, Any], stage: str, evidence_file: str,
) -> dict[str, Any]:
    """Run the existing evidence checks in-process, without a socket."""
    if stage not in ("implemented", "committed"):
        raise SnowError("invalid_stage", "Use --stage implemented or --stage committed.")
    attempt_stage = "implement" if stage == "implemented" else "commit"
    active = store.active_attempt(task["task_id"], attempt_stage)
    if active is None or task["state"] != "running":
        raise SnowError(
            "invalid_stage",
            "This evidence report needs the task to be in that running round.",
            next_steps=(
                "For implementation, use --stage implemented --summary \"...\""
                " from any local shell.",
                "A committed report runs during the commit round.",
            ),
        )
    return handle_report(
        store,
        {
            "op": "report",
            "task_id": task["task_id"],
            "attempt_id": active["attempt_id"],
            "stage": stage,
            "evidence_file": evidence_file,
        },
        require_token=False,
    )
