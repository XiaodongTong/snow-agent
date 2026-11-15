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

from . import task_git
from .errors import SnowError
from .task_store import TaskStore, sha256_hex

_MAX_REQUEST_BYTES = 512 * 1024
_MAX_MESSAGE_BYTES = 64 * 1024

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
            next_steps=("Use the command injected into the current round's prompt.",),
        )


def _inside(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def handle_report(
    store: TaskStore,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Persist one stage report from the task environment."""
    task_id = request.get("task_id")
    attempt_id = request.get("attempt_id")
    stage = request.get("stage")
    token = request.get("token", "")
    evidence = request.get("evidence_file")
    if not isinstance(task_id, str) or not isinstance(attempt_id, str):
        raise SnowError("ipc_request_invalid", "report needs task_id and attempt_id.")
    if stage not in _REPORT_STAGE_OF_ATTEMPT.values():
        raise SnowError(
            "invalid_stage",
            f"Stage must be one of {', '.join(_REPORT_STAGE_OF_ATTEMPT.values())}.",
        )
    if not isinstance(evidence, str) or not evidence:
        raise SnowError("ipc_request_invalid", "report needs an evidence file path.")
    store.get_task(task_id)  # existence check; the attempt binds authorization
    attempt = store.get_attempt(attempt_id)
    _check_token(attempt, token)
    if attempt["task_id"] != task_id or attempt["state"] != "active":
        raise SnowError(
            "stale_attempt",
            "The report does not match the active execution round of this task.",
        )
    expected_attempt_stage = next(
        attempt_stage
        for attempt_stage, report_stage in _REPORT_STAGE_OF_ATTEMPT.items()
        if report_stage == stage
    )
    if attempt["stage"] != expected_attempt_stage:
        raise SnowError(
            "invalid_stage",
            f"Stage {stage!r} cannot be reported in the {attempt['stage']!r} round.",
        )
    if stage == "committed" and store.latest_report(task_id, "implemented") is None:
        raise SnowError(
            "invalid_stage",
            "committed cannot be reported before implemented is accepted.",
        )
    task_dir = store.task_dir(task_id)
    evidence_path = Path(evidence)
    if not _inside(evidence_path, task_dir) or not evidence_path.is_file():
        raise SnowError(
            "invalid_evidence",
            "The evidence file must exist inside the task directory.",
            next_steps=("Write the evidence into the task products directory.",),
        )
    raw = evidence_path.read_bytes()
    if len(raw) > 512 * 1024:
        raise SnowError("invalid_evidence", "The evidence file exceeds its size limit.")
    try:
        data = json.loads(raw.decode("utf-8"))  # structure checked by the worker
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "invalid_evidence",
            "The evidence file is not valid UTF-8 JSON.",
            next_steps=("Regenerate it as JSON with the injected schema.",),
        ) from err
    if not isinstance(data, dict):
        raise SnowError("invalid_evidence", "The evidence file must contain a JSON object.")
    digest = sha256_hex(raw)
    evidence_store = store.evidence_dir(task_id)
    evidence_store.mkdir(parents=True, exist_ok=True, mode=0o700)
    persisted = evidence_store / f"{attempt_id}-{stage}.json"
    tmp = persisted.with_suffix(".tmp")
    with open(tmp, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, persisted)
    os.chmod(persisted, 0o600)
    report, _created = store.record_report(
        task_id=task_id,
        attempt_id=attempt_id,
        stage=stage,
        evidence_sha256=digest,
        evidence_path=str(persisted),
    )
    return {
        "ok": True,
        "status": "accepted",
        "receipt_id": report["receipt_id"],
        "task_id": task_id,
        "stage": stage,
    }


def _load_validated_snapshots(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    step = store.latest_step(task_id, kind="validated")
    if step is None:
        raise SnowError(
            "commit_not_authorized",
            "No valid validation credential exists for this task.",
            next_steps=("Snow must validate the implementation before committing.",),
        )
    return step["detail"]["snapshots"]


def handle_commit(
    store: TaskStore,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Controlled commit requested through the per-task commit script."""
    task_id = request.get("task_id")
    attempt_id = request.get("attempt_id")
    token = request.get("token", "")
    message_path_raw = request.get("commit_message_path")
    if not isinstance(task_id, str) or not isinstance(attempt_id, str):
        raise SnowError("ipc_request_invalid", "commit needs task_id and attempt_id.")
    if not isinstance(message_path_raw, str) or not message_path_raw:
        raise SnowError("ipc_request_invalid", "commit needs a commit message file path.")
    task = store.get_task(task_id)
    attempt = store.get_attempt(attempt_id)
    _check_token(attempt, token)
    if attempt["task_id"] != task_id or attempt["state"] != "active":
        raise SnowError("stale_attempt", "The commit round is no longer active.")
    if attempt["stage"] != "commit":
        raise SnowError(
            "invalid_stage", "Commits are only accepted in the commit stage."
        )
    if task.get("cancel_requested"):
        raise SnowError(
            "invalid_stage",
            "The task is being cancelled; no further commits are accepted.",
        )
    task_dir = store.task_dir(task_id)
    message_path = Path(message_path_raw)
    if not _inside(message_path, task_dir) or not message_path.is_file():
        raise SnowError(
            "invalid_evidence",
            "The commit message file must exist inside the task directory.",
        )
    message = message_path.read_bytes()
    if not message.strip() or len(message) > _MAX_MESSAGE_BYTES:
        raise SnowError(
            "invalid_evidence",
            "The commit message must be non-empty and under 64 KiB.",
        )
    snapshots = _load_validated_snapshots(store, task_id)
    done_steps = store.steps_for(task_id, kind="commit_done")
    already_done = {step["detail"]["repo"]: step["detail"] for step in done_steps}
    no_change_marked = {
        step["detail"]["repo"]
        for step in store.steps_for(task_id, kind="no_change")
    }
    results: list[dict[str, Any]] = []
    message_store = store.evidence_dir(task_id) / f"{attempt_id}-commit-message.txt"
    message_store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    message_store.write_bytes(message)
    os.chmod(message_store, 0o600)
    for snapshot in snapshots:
        repo_path = Path(snapshot["repo_path"])
        if snapshot["repo_path"] in already_done:
            results.append(
                {
                    "repo": snapshot["repo_path"],
                    "parent": already_done[snapshot["repo_path"]]["parent"],
                    "head": already_done[snapshot["repo_path"]]["head"],
                    "already_committed": True,
                }
            )
            continue
        changes = snapshot.get("changes") or []
        if not changes:
            if snapshot["repo_path"] not in no_change_marked:
                store.add_step(
                    task_id,
                    "commit",
                    "no_change",
                    {"repo": snapshot["repo_path"], "baseline": snapshot["head"]},
                )
                no_change_marked.add(snapshot["repo_path"])
            results.append({"repo": snapshot["repo_path"], "no_change": True})
            continue
        intent = task_git.controlled_commit(
            repo_path,
            expected_head=snapshot["head"],
            expected_candidate_tree=snapshot["candidate_tree"],
            expected_changes=changes,
            message_path=message_path,
            commit_label=task_id,
        )
        store.add_step(task_id, "commit", "commit_intent", intent)
        record = task_git.execute_commit(repo_path, intent, message_path)
        store.add_step(task_id, "commit", "commit_done", record)
        already_done[snapshot["repo_path"]] = record
        results.append(record)
    return {"ok": True, "task_id": task_id, "commits": results}


def make_worker_handler(store: TaskStore):
    """Dispatch IPC requests (report/commit) for one worker."""

    def handler(request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if op == "report":
            return handle_report(store, request)
        if op == "commit":
            return handle_commit(store, request)
        raise SnowError("ipc_request_invalid", f"Unknown IPC op {op!r}.")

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
        timeout_s=120.0,
    )
