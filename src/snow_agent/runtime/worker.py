"""Task worker: one process per active task, owning the agent process group.

The worker claims a task from the queue, holds the project/repository locks,
drives the fixed code-change stages (preflight, implement, validate, commit,
finalize) and records every transition in the task store. Daemon restarts do
not touch workers; a dead worker's task is re-verified and requeued by the
daemon, and the next worker re-attaches to a still-running agent round.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty
from typing import Any

from ..core import agent_adapters, delegation, task_contract, task_git, task_ipc
from ..core.errors import SnowError
from ..core.task_store import TaskStore, parse_iso, sha256_hex
from ..core.util import group_alive, process_alive, process_start_time

POLL_S = 0.5
LOCK_RETRY_DELAY_S = 5.0
STOP_VERIFY_TIMEOUT_S = 30.0


class TaskCancelled(Exception):
    """Raised when the persisted cancellation intent is observed."""


class StageBlocked(Exception):
    """Ends the task in the blocked state with a structured reason."""

    def __init__(self, reason: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


class _Locks:
    """OS file locks held by the worker for the whole task duration."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store
        self._fds: list[int] = []
        self._held: set[tuple[str, str]] = set()

    @staticmethod
    def _lock_path(directory: Path, kind: str, key: str) -> Path:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
        return directory / f"{kind}-{digest}.lock"

    def acquire(self, kind: str, key: str) -> bool:
        if (kind, key) in self._held:
            # flock on a second fd of the same file would conflict with our
            # own first lock even inside one process; treat it as held.
            return True
        path = self._lock_path(self._store.locks_dir, kind, key)
        self._store.locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fds.append(fd)
        self._held.add((kind, key))
        return True

    def release(self) -> None:
        while self._fds:
            fd = self._fds.pop()
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        self._held.clear()


class AdoptedAgentProcess(agent_adapters.AgentProcess):
    """A still-running agent round adopted after a worker crash.

    The adapter spawns the agent with ``start_new_session`` so the recorded
    agent pid doubles as the process group id; an adopting worker can observe
    and stop the round without owning the original Popen handle. The stop
    ladder comes from the task's adapter (Antigravity wants SIGINT first).
    """

    def __init__(self, pgid: int, stop_sequence: tuple[tuple[int, float], ...]) -> None:
        super().__init__()
        self._pgid = pgid
        self._stop_sequence = stop_sequence

    @property
    def pid(self) -> int | None:
        return self._pgid

    @property
    def pgid(self) -> int | None:
        return self._pgid

    def poll(self) -> int | None:
        return None if group_alive(self._pgid) else 0

    def wait(self, timeout: float | None = None) -> int | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if not group_alive(self._pgid):
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(POLL_S)

    def group_alive(self) -> bool:
        return group_alive(self._pgid)

    def stop(self, *, grace_s: float = 10.0) -> None:
        for sig, wait_s in self._stop_sequence:
            try:
                os.killpg(self._pgid, sig)
            except (ProcessLookupError, PermissionError):
                return
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if not group_alive(self._pgid):
                    return
                time.sleep(0.2)


class Worker:
    """Drives exactly one claimed task through the fixed stages."""

    def __init__(self, store: TaskStore, task_id: str) -> None:
        self.store = store
        self.task_id = task_id
        self.locks = _Locks(store)
        self.ipc: task_ipc.TaskIpcServer | None = None
        self.proc: agent_adapters.AgentProcess | None = None

    # ---- lifecycle -----------------------------------------------------------

    def _acquire_repo_locks(self, task: dict[str, Any]) -> bool:
        """Hold the frozen repository locks; False when another task owns one."""
        for repo in self.store.repos_for(self.task_id):
            if not self.locks.acquire("repo", repo["common_dir"]):
                self.locks.release()
                self.store.requeue_task(self.task_id, delay_s=LOCK_RETRY_DELAY_S)
                return False
        return True

    def _prepare_locks(self, task: dict[str, Any]) -> bool:
        """Hold the project and repository locks before the SQLite claim.

        Locks precede the claim so a task never shows ``running`` while a live
        worker of an overlapping task owns a repository lock; on contention
        the task stays queued and the daemon retries after its spawn delay.
        Discovery failures (not a git project, submodules) block the task
        instead of leaving it queued forever.
        """
        if task["stage"] == "preflight":
            repos = task_git.discover_repos(Path(task["project_key"]))
            repo_keys = [repo.common_dir for repo in repos]
        else:
            repo_keys = [
                repo["common_dir"] for repo in self.store.repos_for(self.task_id)
            ]
        if not self.locks.acquire("proj", task["project_key"]):
            self.locks.release()
            return False
        for key in repo_keys:
            if not self.locks.acquire("repo", key):
                self.locks.release()
                return False
        return True

    def run(self) -> int:
        started_at = process_start_time(os.getpid()) or ""
        task = self.store.get_task(self.task_id)
        if task["state"] != "queued":
            return 0  # cancelled or claimed elsewhere between spawn and run
        try:
            if not self._prepare_locks(task):
                return 0
        except SnowError as err:
            current = self.store.get_task(self.task_id)
            if current["state"] == "queued":
                self.store.set_blocked(
                    self.task_id, err.code, {"message": err.message, **err.details}
                )
            return 0
        if not self.store.claim_task(self.task_id, os.getpid(), started_at):
            self.locks.release()
            return 0
        try:
            self._check_cancel(task)
            while True:
                task = self.store.get_task(self.task_id)
                stage = task["stage"]
                if stage == "preflight":
                    next_stage = self._run_preflight(task)
                elif stage == "implement":
                    next_stage = self._run_implement(task)
                elif stage == "validate":
                    next_stage = self._run_validate(task)
                elif stage == "commit":
                    next_stage = self._run_commit(task)
                elif stage == "finalize":
                    self._run_finalize(task)
                    print(f"[worker] {self.task_id} completed", flush=True)
                    return 0
                else:
                    raise StageBlocked("unknown_stage", {"stage": stage})
                if next_stage is None:
                    return 0  # terminal or requeued elsewhere
                print(f"[worker] {self.task_id} stage {stage} -> {next_stage}", flush=True)
                self.store.set_stage(self.task_id, next_stage)
        except TaskCancelled:
            print(f"[worker] {self.task_id} cancelling", flush=True)
            self._finish_cancellation()
            return 0
        except StageBlocked as blocked:
            print(f"[worker] {self.task_id} blocked: {blocked.reason}", flush=True)
            self.store.set_blocked(self.task_id, blocked.reason, blocked.detail)
            return 0
        except SnowError as err:
            print(f"[worker] {self.task_id} blocked: {err.code}", flush=True)
            self.store.set_blocked(self.task_id, err.code, {"message": err.message, **err.details})
            return 0
        except Exception as err:  # noqa: BLE001 - a worker never dies silently
            print(f"[worker] {self.task_id} worker_error: {err}", flush=True)
            self.store.set_blocked(
                self.task_id, "worker_error", {"message": f"{type(err).__name__}: {err}"[:500]}
            )
            return 0
        finally:
            self._teardown()

    def _teardown(self) -> None:
        if self.ipc is not None:
            self.ipc.stop()
            self.ipc = None
        self.locks.release()

    # ---- shared helpers --------------------------------------------------------

    def _check_cancel(self, task: dict[str, Any] | None = None) -> None:
        task = task or self.store.get_task(self.task_id)
        if task.get("cancel_requested"):
            raise TaskCancelled()

    def _ensure_ipc(self) -> None:
        if self.ipc is not None:
            return
        server = task_ipc.TaskIpcServer(
            self.store.socket_path(self.task_id), task_ipc.make_worker_handler(self.store)
        )
        server.start()
        self.ipc = server

    def _adopt(self, pgid: int) -> AdoptedAgentProcess:
        """Adopt a recorded agent round with its product's stop ladder."""
        agent = self.store.get_task(self.task_id)["agent"]
        return AdoptedAgentProcess(pgid, agent_adapters.stop_sequence(agent))

    def _stop_agent(self) -> None:
        if self.proc is not None:
            self.proc.stop()
        for stage in ("implement", "commit"):
            attempt = self.store.active_attempt(self.task_id, stage)
            if attempt and attempt.get("agent_pid"):
                self._adopt(int(attempt["agent_pid"])).stop()

    def _verify_all_agent_groups_stopped(self) -> bool:
        """Cancellation only concludes after every writer is confirmed gone."""
        deadline = time.monotonic() + STOP_VERIFY_TIMEOUT_S
        while time.monotonic() < deadline:
            alive = False
            for stage in ("implement", "commit"):
                attempt = self.store.active_attempt(self.task_id, stage)
                if attempt and attempt.get("agent_pid") and group_alive(
                    int(attempt["agent_pid"])
                ):
                    alive = True
            if self.proc is not None and self.proc.group_alive():
                alive = True
            if not alive:
                return True
            time.sleep(0.5)
        return False

    def _wait_report(self, stage: str, attempt_id: str, timeout_s: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            report = self.store.report_for(self.task_id, attempt_id, stage)
            if report is not None:
                return report
            time.sleep(0.25)
        return self.store.report_for(self.task_id, attempt_id, stage)

    def _persist_session(self, proc: agent_adapters.AgentProcess) -> None:
        if proc.session_id is None:
            return
        task = self.store.get_task(self.task_id)
        if task.get("session_id") != proc.session_id:
            self.store.update_task(self.task_id, session_id=proc.session_id)

    def _adapter(self):
        agent = self.store.get_task(self.task_id)["agent"]
        adapter_cls = agent_adapters.adapter_for(agent)
        return adapter_cls()

    def _agent_env(self, attempt: dict[str, Any], token: str) -> dict[str, str]:
        return {
            "SNOW_TASK_ID": self.task_id,
            "SNOW_ATTEMPT_ID": attempt["attempt_id"],
            "SNOW_TASK_SOCKET": str(self.store.socket_path(self.task_id)),
            "SNOW_REPORT_TOKEN": token,
        }

    def _recorded_commits(self) -> dict[str, dict[str, Any]]:
        return {
            step["detail"]["repo"]: step["detail"]
            for step in self.store.steps_for(self.task_id, kind="commit_done")
        }

    # ---- agent rounds -----------------------------------------------------------

    def _launch_round(
        self,
        task: dict[str, Any],
        stage: str,
        prompt: str,
        *,
        authorized: bool,
    ) -> tuple[dict[str, Any], agent_adapters.AgentProcess]:
        """Create or adopt one agent round for ``stage``.

        ``authorized`` marks a user-authorized round (fresh start or resume);
        automatic continuation rounds are created as ``missing_report``.
        """
        self._check_cancel()
        active = self.store.active_attempt(self.task_id, stage)
        if active is not None and process_alive(
            active.get("agent_pid"), active.get("agent_started_at")
        ):
            print(
                f"[worker] {self.task_id} adopting live {stage} round"
                f" (pgid {active['agent_pid']})",
                flush=True,
            )
            return active, self._adopt(int(active["agent_pid"]))
        if active is not None:
            self.store.finish_attempt(active["attempt_id"], "aborted")
        prior = self.store.attempts_for(self.task_id, stage)
        if authorized and not prior:
            kind = "start"
        elif authorized and prior:
            kind = "repair" if task.get("blocked_reason") == "validation_failed" else "resume"
        else:
            kind = "missing_report"
        print(
            f"[worker] {self.task_id} starting {stage} round kind={kind}", flush=True
        )
        token = secrets.token_hex(16)
        deadline = self.store.stage_deadline(self.task_id, stage)
        if deadline is None or kind in ("start", "resume", "repair"):
            deadline = delegation.stage_deadline_iso()
            if prior:
                self.store.refresh_stage_deadline(self.task_id, stage, deadline)
        attempt = self.store.create_attempt(
            self.task_id,
            stage,
            kind,
            deadline_at=deadline,
            report_token_digest=sha256_hex(token.encode("utf-8")),
        )
        if task.get("resume_granted"):
            self.store.update_task(self.task_id, resume_granted=0)
        task_contract.write_commit_script(self.store.task_dir(self.task_id))
        spec = agent_adapters.AgentStartSpec(
            cwd=Path(task["project_key"]),
            task_dir=self.store.task_dir(self.task_id),
            prompt=prompt,
            env=self._agent_env(attempt, token),
            attach=Path(task["input_path"]) if task.get("input_path") else None,
        )
        adapter = self._adapter()
        if task.get("session_id"):
            proc = adapter.resume(task["session_id"], spec)
        else:
            proc = adapter.start(spec)
        started = process_start_time(proc.pid) if proc.pid else None
        self.store.update_attempt(
            attempt["attempt_id"], agent_pid=proc.pid, agent_started_at=started
        )
        return attempt, proc

    def _observe_round(
        self, attempt: dict[str, Any], proc: agent_adapters.AgentProcess
    ) -> int | None:
        """Wait for the round to end; enforce deadline and cancellation."""
        deadline = parse_iso(attempt["deadline_at"]) if attempt.get("deadline_at") else None
        turn_failed = False
        while True:
            self._check_cancel()
            self._persist_session(proc)
            while True:
                try:
                    event = proc.events.get_nowait()
                except Empty:
                    break
                if event.get("type") == "turn.failed":
                    turn_failed = True
            rc = proc.poll()
            if rc is not None:
                rc = proc.wait(timeout=5)
                # The round is over: capture anything parsed in the final
                # window (session id, late turn events) before reporting.
                self._persist_session(proc)
                while True:
                    try:
                        event = proc.events.get_nowait()
                    except Empty:
                        break
                    if event.get("type") == "turn.failed":
                        turn_failed = True
                return (rc if rc is not None else 1) if turn_failed else rc
            if deadline is not None and datetime.now(timezone.utc) > deadline:
                proc.stop()
                self._verify_writes_stopped(proc)
                raise StageBlocked(
                    "stage_deadline",
                    {"stage": attempt["stage"], "deadline_at": attempt.get("deadline_at")},
                )
            time.sleep(POLL_S)

    def _verify_writes_stopped(self, proc: agent_adapters.AgentProcess) -> None:
        deadline = time.monotonic() + STOP_VERIFY_TIMEOUT_S
        while time.monotonic() < deadline:
            if not proc.group_alive():
                return
            time.sleep(0.5)
        raise StageBlocked("agent_processes_alive", {"pgid": proc.pgid})

    def _agent_round(
        self,
        task: dict[str, Any],
        *,
        stage: str,
        report_stage: str,
        initial_prompt: str,
        initial_authorized: bool,
    ) -> dict[str, Any]:
        """Run agent rounds until the stage report is accepted or the task blocks."""
        cli = delegation.cli_invocation()
        task_dir = self.store.task_dir(self.task_id)
        prompt = initial_prompt
        authorized = initial_authorized
        while True:
            attempt, proc = self._launch_round(task, stage, prompt, authorized=authorized)
            self.proc = proc
            rc = self._observe_round(attempt, proc)
            self._verify_writes_stopped(proc)
            report = self._wait_report(
                report_stage, attempt["attempt_id"], delegation.REPORT_GRACE_S
            )
            if report is not None:
                self.store.finish_attempt(attempt["attempt_id"], "done")
                return report
            if rc not in (0, None):
                stderr_tail = (getattr(proc, "stderr_tail", "") or "")[-400:]
                detail: dict[str, Any] = {"stage": stage, "exit_code": rc}
                if stderr_tail:
                    detail["stderr_tail"] = stderr_tail
                raise StageBlocked("agent_failed", detail)
            if self.store.consecutive_missing_reports(self.task_id, stage) >= (
                delegation.MAX_MISSING_REPORTS
            ):
                raise StageBlocked("missing_report", {"stage": stage})
            known = None
            if report_stage == "committed":
                known = [
                    {"repo": repo, "head": record["head"]}
                    for repo, record in self._recorded_commits().items()
                ]
            prompt = task_contract.build_missing_report_prompt(
                task_id=self.task_id,
                stage=report_stage,
                task_dir=task_dir,
                cli_argv=cli,
                known_commits=known,
            )
            authorized = False  # automatic continuation rounds only
            task = self.store.get_task(self.task_id)

    # ---- stages -----------------------------------------------------------------

    def _run_preflight(self, task: dict[str, Any]) -> str | None:
        try:
            repos = task_git.discover_repos(Path(task["project_key"]))
            for repo in repos:
                task_git.preflight_repo(repo)
        except SnowError as err:
            raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
        for repo in repos:
            if not self.locks.acquire("repo", repo.common_dir):
                self.locks.release()
                self.store.requeue_task(self.task_id, delay_s=LOCK_RETRY_DELAY_S)
                return None
        self.store.freeze_repos(
            self.task_id,
            [
                {
                    "repo_path": repo.repo_path,
                    "git_dir": repo.git_dir,
                    "common_dir": repo.common_dir,
                    "baseline_head": repo.baseline_head,
                    "baseline_branch": repo.baseline_branch,
                }
                for repo in repos
            ],
        )
        products = self.store.task_dir(self.task_id) / "products"
        products.mkdir(parents=True, exist_ok=True)
        (products / "repos.txt").write_text(
            "".join(f"{repo.repo_path}\n" for repo in repos),
            encoding="utf-8",
        )
        self.store.add_step(
            self.task_id,
            "preflight",
            "preflight_done",
            {"repos": [repo.repo_path for repo in repos]},
        )
        return "implement"

    def _run_implement(self, task: dict[str, Any]) -> str | None:
        self._ensure_ipc()
        if (
            self.store.latest_report(self.task_id, "implemented") is not None
            and not task.get("resume_granted")
        ):
            return "validate"
        task_dir = self.store.task_dir(self.task_id)
        cli = delegation.cli_invocation()
        prior = self.store.attempts_for(self.task_id, "implement")
        if prior and task.get("blocked_reason") == "validation_failed":
            failure_step = self.store.latest_step(self.task_id, kind="validation_failed")
            prompt = task_contract.build_repair_prompt(
                task_id=self.task_id,
                failure=(failure_step or {}).get("detail", {}),
                cli_argv=cli,
            )
            authorized = True
        elif prior:
            prompt = task_contract.build_missing_report_prompt(
                task_id=self.task_id,
                stage="implemented",
                task_dir=task_dir,
                cli_argv=cli,
            )
            authorized = not task.get("resume_granted")
        else:
            prompt = task_contract.build_implement_prompt(
                task_id=self.task_id,
                input_path=Path(task["input_path"]),
                task_dir=task_dir,
                project_root=task["project_key"],
                cli_argv=cli,
            )
            authorized = True
        self._agent_round(
            task,
            stage="implement",
            report_stage="implemented",
            initial_prompt=prompt,
            initial_authorized=authorized,
        )
        return "validate"

    def _run_validate(self, task: dict[str, Any]) -> str | None:
        report = self.store.latest_report(self.task_id, "implemented")
        if report is None:
            raise StageBlocked("missing_report", {"stage": "implement"})
        data = task_contract.read_evidence_file(Path(report["evidence_path"]))
        repos = self.store.repos_for(self.task_id)
        repo_paths = [repo["repo_path"] for repo in repos]
        snapshots = {
            repo["repo_path"]: task_git.snapshot_repo(Path(repo["repo_path"])) for repo in repos
        }
        try:
            parsed = task_contract.validate_implemented_evidence(
                data,
                task_dir=self.store.task_dir(self.task_id),
                repo_paths=repo_paths,
                snapshots=snapshots,
            )
        except SnowError as err:
            raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
        failures: list[dict[str, Any]] = []
        for entry in parsed["validation"]:
            run = self.store.add_step(
                self.task_id,
                "validate",
                "validation_run",
                {"repo": entry["repo"], "argv": entry["argv"]},
            )
            result = task_git.run_validation_command(Path(entry["repo"]), entry["argv"])
            self.store.add_step(
                self.task_id,
                "validate",
                "validation_result",
                {
                    "run_id": run["id"],
                    "repo": entry["repo"],
                    "argv": entry["argv"],
                    "exit_code": result["exit_code"],
                    "summary": result["summary"],
                },
            )
            if result["exit_code"] != 0:
                failures.append(
                    {
                        "argv": entry["argv"],
                        "exit_code": result["exit_code"],
                        "summary": (result["summary"] or "")[-2000:],
                    }
                )
        fresh = {
            repo["repo_path"]: task_git.snapshot_repo(Path(repo["repo_path"])) for repo in repos
        }
        for repo_path, before in snapshots.items():
            after = fresh[repo_path]
            if (
                before.head != after.head
                or before.candidate_tree != after.candidate_tree
                or before.changes != after.changes
            ):
                raise StageBlocked("validation_drift", {"repo": repo_path})
        if failures:
            self.store.add_step(
                self.task_id, "validate", "validation_failed", {"failures": failures}
            )
            raise StageBlocked("validation_failed", {"failures": failures})
        self.store.add_step(
            self.task_id,
            "validate",
            "validated",
            {"snapshots": [snapshots[repo].to_dict() for repo in repo_paths]},
        )
        return "commit"

    def _run_commit(self, task: dict[str, Any]) -> str | None:
        self._ensure_ipc()
        if (
            self.store.latest_report(self.task_id, "committed") is not None
            and not task.get("resume_granted")
        ):
            return "finalize"
        if not task.get("session_id"):
            raise StageBlocked("no_session_to_resume", {"stage": "commit"})
        cli = delegation.cli_invocation()
        task_dir = self.store.task_dir(self.task_id)
        prior = self.store.attempts_for(self.task_id, "commit")
        if prior:
            known = [
                {"repo": repo, "head": record["head"]}
                for repo, record in self._recorded_commits().items()
            ]
            prompt = task_contract.build_missing_report_prompt(
                task_id=self.task_id,
                stage="committed",
                task_dir=task_dir,
                cli_argv=cli,
                known_commits=known or None,
            )
            authorized = not task.get("resume_granted")
        else:
            prompt = task_contract.build_commit_prompt(
                task_id=self.task_id, task_dir=task_dir, cli_argv=cli
            )
            authorized = True
        self._agent_round(
            task,
            stage="commit",
            report_stage="committed",
            initial_prompt=prompt,
            initial_authorized=authorized,
        )
        return "finalize"

    def _run_finalize(self, task: dict[str, Any]) -> str | None:
        report = self.store.latest_report(self.task_id, "committed")
        if report is None:
            raise StageBlocked("missing_report", {"stage": "commit"})
        data = task_contract.read_evidence_file(Path(report["evidence_path"]))
        validated = self.store.latest_step(self.task_id, kind="validated")
        if validated is None:
            raise StageBlocked("commit_not_authorized", {})
        snapshots = {
            snapshot["repo_path"]: snapshot for snapshot in validated["detail"]["snapshots"]
        }
        repo_paths = list(snapshots)
        no_change = all(not snapshot.get("changes") for snapshot in snapshots.values())
        try:
            task_contract.validate_committed_evidence(
                data,
                repo_paths=repo_paths,
                recorded_commits=self._recorded_commits(),
                no_change=no_change,
            )
        except SnowError as err:
            raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
        done = self._recorded_commits()
        no_change_marked = {
            step["detail"]["repo"]
            for step in self.store.steps_for(self.task_id, kind="no_change")
        }
        try:
            for repo in self.store.repos_for(self.task_id):
                record = done.get(repo["repo_path"])
                if record is not None:
                    task_git.finalize_repo_check(
                        Path(repo["repo_path"]),
                        baseline_head=repo["baseline_head"],
                        recorded_head=record["head"],
                        recorded_parent=record["parent"],
                        candidate_tree=snapshots[repo["repo_path"]]["candidate_tree"],
                    )
                elif repo["repo_path"] in no_change_marked or not snapshots[repo["repo_path"]].get(
                    "changes"
                ):
                    task_git.finalize_repo_check(
                        Path(repo["repo_path"]),
                        baseline_head=repo["baseline_head"],
                        recorded_head=None,
                        candidate_tree=None,
                    )
                else:
                    # A repo with validated changes but no commit yet (e.g. a
                    # partial multi-repo failure): continue the commit stage;
                    # it skips repositories that already committed.
                    self.store.add_step(
                        self.task_id,
                        "finalize",
                        "finalize_incomplete",
                        {"repo": repo["repo_path"]},
                    )
                    return "commit"
        except SnowError as err:
            raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
        self.store.update_task(
            self.task_id, state="completed", blocked_reason=None, blocked_detail=None
        )
        self.store.add_step(self.task_id, "finalize", "completed", {})
        return None

    # ---- cancellation --------------------------------------------------------------

    def _finish_cancellation(self) -> None:
        self._stop_agent()
        if not self._verify_all_agent_groups_stopped():
            self.store.set_blocked(
                self.task_id,
                "cancel_stop_failed",
                {"message": "The agent process group could not be confirmed stopped."},
            )
            return
        task = self.store.get_task(self.task_id)
        dirty: list[dict[str, Any]] = []
        for repo in self.store.repos_for(self.task_id):
            status = task_git.run_git(Path(repo["repo_path"]), "status", "--porcelain")
            if status.strip():
                dirty.append({"repo": repo["repo_path"], "status": status.strip()[-1000:]})
        self.store.add_step(
            self.task_id, task["stage"], "cancel_verified", {"dirty_repos": dirty}
        )
        if not dirty:
            self.store.update_task(self.task_id, state="cancelled")
        else:
            self.store.set_blocked(
                self.task_id,
                "cancel_residual_changes",
                {
                    "message": "Cancellation stopped the agent; the workspace still"
                    " has changes.",
                    "dirty_repos": dirty,
                },
            )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m snow_agent.runtime.worker TASK_ID", file=sys.stderr)
        return 2
    store = TaskStore()
    store.init()
    return Worker(store, argv[1]).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
