"""Task worker: one process per active task, owning the agent process group.

The worker claims a task from the queue, holds the project/repository locks
and records every transition in the task store. ``coding`` drives preflight
(where the agent first commits changes already in the worktree), implement,
commit and finalize. ``free`` hands the prompt to the agent and finishes when
that process exits; it does not check the worktree or create a git commit.

Failed executions (agent failures, missing reports, startup errors) converge
into one bounded recovery cycle: the store schedules the next attempt with a
database delay, the worker exits without sleeping on the locks, and once the
budget is spent the task parks in ``paused`` for a user resume. Persisted
pause/cancel/delete requests share one stop flow: stop the agent groups,
verify writes ended, roll back the task's own uncommitted changes, then apply
the requested end state. Daemon restarts do not touch workers; a dead
worker's task is re-verified and requeued by the daemon, and the next worker
re-attaches to a still-running agent round.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import sys
import time
from pathlib import Path
from queue import Empty
from typing import Any

from ..core import (
    agent_adapters,
    delegation,
    model_selection,
    task_archive,
    task_contract,
    task_git,
    task_ipc,
)
from ..core.errors import SnowError
from ..core.task_store import TaskStore, sha256_hex
from ..core.util import group_alive, process_alive, process_start_time

POLL_S = delegation.env_float("SNOW_WORKER_POLL_S", 0.5)
LOCK_RETRY_DELAY_S = delegation.env_float("SNOW_WORKER_LOCK_RETRY_S", 5.0)
STOP_VERIFY_TIMEOUT_S = 30.0
MAX_PENDING_COMMIT_ROUNDS = 2
PENDING_ROUND_STEP = "pending_commit_round"
PENDING_CHECKED_STEP = "pending_commit_checked"
# Stages whose attempts own an agent process group.
AGENT_STAGES = ("preflight", "implement", "commit")


class TaskStopRequested(Exception):
    """Raised when a persisted pause/cancel/delete request is observed."""

    def __init__(self, action: str) -> None:
        super().__init__(action)
        self.action = action


# Retained name for pickled/persisted references to the stop signal.
TaskCancelled = TaskStopRequested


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

    def _frozen_repos(self) -> list[dict[str, Any]]:
        """Frozen repos with ``common_dir`` healed when an older build mis-resolved it."""
        repos = self.store.repos_for(self.task_id)
        healed = [task_git.heal_common_dir(repo) for repo in repos]
        if any(
            healed_repo["common_dir"] != repo["common_dir"]
            for healed_repo, repo in zip(healed, repos, strict=True)
        ):
            self.store.freeze_repos(
                self.task_id,
                [
                    {
                        "repo_path": repo["repo_path"],
                        "git_dir": repo["git_dir"],
                        "common_dir": repo["common_dir"],
                        "baseline_head": repo["baseline_head"],
                        "baseline_branch": repo["baseline_branch"],
                    }
                    for repo in healed
                ],
            )
        return healed

    def _acquire_repo_locks(self, task: dict[str, Any]) -> bool:
        """Hold the frozen repository locks; False when another task owns one."""
        for repo in self._frozen_repos():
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
        if delegation.is_free_workflow(task.get("workflow")):
            # Project lock only. Free delegation does not discover git repos,
            # so a dirty or non-git directory is not a preflight failure.
            if not self.locks.acquire("proj", task["project_key"]):
                self.locks.release()
                return False
            return True
        if task["stage"] == "preflight":
            repos = task_git.discover_repos(Path(task["project_key"]))
            repo_keys = [repo.common_dir for repo in repos]
        else:
            repo_keys = [repo["common_dir"] for repo in self._frozen_repos()]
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
        try:
            task = self.store.get_task(self.task_id)
        except SnowError:
            return 0  # deleted between spawn and run
        if task["state"] != "queued":
            return 0  # cancelled or claimed elsewhere between spawn and run
        stop_action = delegation.pending_stop_action(task)
        if stop_action is not None:
            # Finish the stop before project discovery: a project whose
            # preflight deterministically fails (e.g. not a git work tree)
            # would otherwise never reach the stop check. The claim keeps any
            # competing worker out while we finish it.
            if not self.store.claim_task(self.task_id, os.getpid(), started_at):
                return 0
            try:
                self._finish_stop(stop_action)
            except SnowError as err:
                self._record_stop_failure(err)
            return 0
        try:
            if not self._prepare_locks(task):
                return 0
        except SnowError as err:
            current = self.store.find_task(self.task_id)
            if current is not None and current["state"] == "queued":
                self._converge_failure(err.code, {"message": err.message, **err.details})
            return 0
        if not self.store.claim_task(self.task_id, os.getpid(), started_at):
            self.locks.release()
            return 0
        try:
            self._check_stop()  # fresh read: a request may have landed pre-claim
            while True:
                task = self.store.get_task(self.task_id)
                stage = task["stage"]
                free = delegation.is_free_workflow(task.get("workflow"))
                if stage == "preflight":
                    next_stage = (
                        self._run_free_preflight(task) if free else self._run_preflight(task)
                    )
                elif stage == "implement":
                    next_stage = self._run_free_agent(task) if free else self._run_implement(task)
                elif stage == "validate":
                    # Resume persisted tasks from older installations without
                    # changing stored rows or running external test commands.
                    if free:
                        next_stage = "finalize"
                    else:
                        ready = (
                            task_ipc.implementation_ready(self.store, self.task_id)
                            and not delegation.implementation_invalidated(
                                self.store, self.task_id
                            )
                        )
                        next_stage = "commit" if ready else "implement"
                elif stage == "commit":
                    # Free tasks must not commit even if a crash left this stage.
                    next_stage = "finalize" if free else self._run_commit(task)
                elif stage == "finalize":
                    next_stage = (
                        self._run_free_finish(task) if free else self._run_finalize(task)
                    )
                    if next_stage is None:
                        print(f"[worker] {self.task_id} completed", flush=True)
                        return 0
                else:
                    raise StageBlocked("unknown_stage", {"stage": stage})
                if next_stage is None:
                    return 0  # terminal or requeued elsewhere
                print(f"[worker] {self.task_id} stage {stage} -> {next_stage}", flush=True)
                self.store.set_stage(self.task_id, next_stage)
        except TaskStopRequested as stop:
            print(f"[worker] {self.task_id} stopping ({stop.action})", flush=True)
            try:
                self._finish_stop(stop.action)
            except SnowError as err:
                self._record_stop_failure(err)
            return 0
        except StageBlocked as blocked:
            print(f"[worker] {self.task_id} failure: {blocked.reason}", flush=True)
            self._converge_failure(blocked.reason, blocked.detail)
            return 0
        except SnowError as err:
            print(f"[worker] {self.task_id} failure: {err.code}", flush=True)
            self._converge_failure(err.code, {"message": err.message, **err.details})
            return 0
        except Exception as err:  # noqa: BLE001 - a worker never dies silently
            print(f"[worker] {self.task_id} worker_error: {err}", flush=True)
            self._converge_failure(
                "worker_error", {"message": f"{type(err).__name__}: {err}"[:500]}
            )
            return 0
        finally:
            self._teardown()

    def _converge_failure(self, reason: str, detail: dict[str, Any] | None) -> None:
        """One failed execution: bounded retry with backoff, or paused."""
        if reason in delegation.VERIFY_BLOCK_REASONS:
            # Not a failed execution: something still needs re-verification
            # (e.g. a process group that refused to stop). Keep it blocked.
            self.store.set_blocked(self.task_id, reason, detail)
            return
        verdict = delegation.record_execution_failure(
            self.store, self.task_id, reason, detail
        )
        if verdict.get("action") == "retry":
            print(
                f"[worker] {self.task_id} retry scheduled at"
                f" {verdict.get('not_before')} (attempt"
                f" {verdict.get('attempt_count')} of"
                f" {delegation.MAX_TASK_ATTEMPTS})",
                flush=True,
            )

    def _record_stop_failure(self, err: SnowError) -> None:
        """The stop could not conclude; keep it pending and reviewable."""
        current = self.store.find_task(self.task_id)
        if current is None:
            return
        print(f"[worker] {self.task_id} stop failed: {err.code}", flush=True)
        self.store.set_blocked(
            self.task_id,
            err.code,
            {"message": err.message, **err.details},
        )

    def _teardown(self) -> None:
        if self.ipc is not None:
            self.ipc.stop()
            self.ipc = None
        self.locks.release()

    # ---- shared helpers --------------------------------------------------------

    def _check_stop(self, task: dict[str, Any] | None = None) -> None:
        task = task or self.store.get_task(self.task_id)
        action = delegation.pending_stop_action(task)
        if action is not None:
            raise TaskStopRequested(action)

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
        delegation.stop_task_agents(self.store, self.store.get_task(self.task_id))

    def _verify_all_agent_groups_stopped(self) -> bool:
        """A stop only concludes after every writer is confirmed gone."""
        extra = ()
        if self.proc is not None and self.proc.pgid is not None:
            extra = (self.proc.pgid,)
        return delegation.wait_groups_stopped(
            self.store, self.store.get_task(self.task_id), extra_pgids=extra
        )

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
            "SNOW_TASK_DIR": str(self.store.task_dir(self.task_id)),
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
        kind_override: str | None = None,
        continue_latest: bool = False,
        use_task_session: bool = True,
    ) -> tuple[dict[str, Any], agent_adapters.AgentProcess]:
        """Create or adopt one agent round for ``stage``.

        ``authorized`` marks a user-authorized round (fresh start or resume);
        automatic continuation rounds are created as ``missing_report`` unless
        ``kind_override`` specifies a dedicated kind (such as
        ``credential_recovery``).
        """
        self._check_stop()
        if kind_override is None:
            active, agent_alive = delegation.attempt_agent_alive(self.store, task)
            if active is not None and agent_alive:
                print(
                    f"[worker] {self.task_id} adopting live {stage} round"
                    f" (pgid {active['agent_pid']})",
                    flush=True,
                )
                return active, self._adopt(int(active["agent_pid"]))
            if active is not None:
                self.store.finish_attempt(active["attempt_id"], "aborted")
        if kind_override is not None:
            kind = kind_override
        else:
            prior = self.store.attempts_for(self.task_id, stage)
            if authorized and not prior:
                kind = "start"
            elif authorized and prior:
                kind = "resume"
            else:
                kind = "missing_report"
        print(
            f"[worker] {self.task_id} starting {stage} round kind={kind}", flush=True
        )
        token = secrets.token_hex(16)
        attempt = self.store.create_attempt(
            self.task_id,
            stage,
            kind,
            report_token_digest=sha256_hex(token.encode("utf-8")),
        )
        if task.get("resume_granted") and kind_override is None:
            self.store.update_task(self.task_id, resume_granted=0)
        spec = agent_adapters.AgentStartSpec(
            cwd=Path(task["project_key"]),
            task_dir=self.store.task_dir(self.task_id),
            prompt=prompt,
            env=self._agent_env(attempt, token),
            attach=Path(task["input_path"]) if task.get("input_path") else None,
            selection=model_selection.read_selection(self.store.task_dir(self.task_id)),
        )
        adapter = self._adapter()
        session_id = task.get("session_id") if use_task_session else None
        if session_id:
            proc = adapter.resume(session_id, spec)
        elif continue_latest and hasattr(adapter, "continue_latest"):
            proc = adapter.continue_latest(spec)
        else:
            proc = adapter.start(spec)
        started = process_start_time(proc.pid) if proc.pid else None
        expires_at = getattr(proc, "credential_expires_at", None)
        self.store.update_attempt(
            attempt["attempt_id"],
            agent_pid=proc.pid,
            agent_started_at=started,
            credential_expires_at=expires_at,
        )
        attempt["agent_pid"] = proc.pid
        attempt["agent_started_at"] = started
        attempt["credential_expires_at"] = expires_at
        return attempt, proc

    def _sleep_stop_aware(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            self._check_stop()
            time.sleep(min(POLL_S, max(0.0, deadline - time.monotonic())))

    def _handle_credential_expiry(
        self,
        *,
        attempt: dict[str, Any],
        proc: agent_adapters.AgentProcess,
        rc: int | None,
        stage: str,
        recovery_state: dict[str, Any],
        started_mono: float,
        started_wall: float,
        continuation: str,
        extra_detail: dict[str, Any] | None = None,
    ) -> bool:
        """Classify a failed round for credential-expiry recovery.

        Returns True when the caller should immediately launch a recovery round
        (without consuming the execution failure retry budget). Raises
        ``StageBlocked("credential_expired", ...)`` when consecutive rapid
        credential expiries hit the convergence boundary. Returns False for
        ordinary non-expiry failures.
        """
        if not proc.is_credential_expired(rc):
            return False
        ended_mono = time.monotonic()
        ended_wall = time.time()
        expires_at = attempt.get("credential_expires_at") or getattr(
            proc, "credential_expires_at", None
        )
        recovery_count = int(recovery_state["count"])
        consecutive_rapid = int(recovery_state["consecutive_rapid"])
        if recovery_count == 0:
            rapid = False
            consecutive_rapid = 0
        else:
            rapid = delegation.is_rapid_credential_failure(
                duration_s=max(0.0, ended_mono - started_mono),
                started_wall_s=started_wall,
                ended_wall_s=ended_wall,
                credential_expires_at=expires_at,
                previous_expires_at=recovery_state.get("previous_expires_at"),
            )
            consecutive_rapid = consecutive_rapid + 1 if rapid else 0
        self.store.finish_attempt(attempt["attempt_id"], "credential_expired")
        stderr_tail = (getattr(proc, "stderr_tail", "") or "")[-400:]
        if consecutive_rapid >= delegation.MAX_RAPID_CREDENTIAL_FAILURES:
            detail: dict[str, Any] = {
                "stage": stage,
                "exit_code": rc,
                "recoveries": recovery_count,
                "rapid_failures": consecutive_rapid,
                "message": (
                    "The agent credential expired repeatedly immediately after"
                    " refresh; automatic recovery stopped to prevent an"
                    " infinite loop."
                ),
                **(extra_detail or {}),
            }
            if expires_at:
                detail["credential_expires_at"] = expires_at
            if stderr_tail:
                detail["stderr_tail"] = stderr_tail
            raise StageBlocked("credential_expired", detail)
        recovery_count += 1
        recovery_state["count"] = recovery_count
        recovery_state["consecutive_rapid"] = consecutive_rapid
        recovery_state["previous_expires_at"] = expires_at
        step_detail: dict[str, Any] = {
            "attempt_id": attempt["attempt_id"],
            "round_no": attempt.get("round_no"),
            "continuation": continuation,
            "exit_code": rc,
            "recovery_count": recovery_count,
            "rapid_failures": consecutive_rapid,
        }
        if expires_at:
            step_detail["credential_expires_at"] = expires_at
        self.store.add_step(
            self.task_id, stage, "credential_expired_recovery", step_detail
        )
        print(
            f"[worker] {self.task_id} stage={stage} credential expired"
            f" (recovery #{recovery_count}, continuation={continuation},"
            f" rapid={consecutive_rapid})",
            flush=True,
        )
        if rapid:
            self._sleep_stop_aware(delegation.CREDENTIAL_RAPID_DELAY_S)
        return True

    def _observe_round(
        self, proc: agent_adapters.AgentProcess, *, persist_session: bool = True
    ) -> int | None:
        """Wait for the round to end and check for stop requests.

        ``persist_session`` is False for the preflight pending-commit round,
        whose session must not become the task session.
        """
        turn_failed = False
        while True:
            self._check_stop()
            if persist_session:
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
                if persist_session:
                    self._persist_session(proc)
                while True:
                    try:
                        event = proc.events.get_nowait()
                    except Empty:
                        break
                    if event.get("type") == "turn.failed":
                        turn_failed = True
                return (rc if rc is not None else 1) if turn_failed else rc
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
        """Run one agent round; a round without a report is a budget failure.

        Automatic retries are scheduled by the store with a database delay, so
        this method never sleeps holding the project locks: it returns to the
        daemon, which respawns a worker once the backoff expires. Mid-round
        gateway credential expiry (e.g. ZCode token expiry) recovers in-worker
        by re-resolving credentials and continuing the original session without
        consuming the failure retry budget.
        """
        recovery_state: dict[str, Any] = {
            "count": 0,
            "consecutive_rapid": 0,
            "previous_expires_at": None,
        }
        prompt = initial_prompt
        authorized = initial_authorized
        kind_override: str | None = None
        continue_latest = False
        current_task = task
        while True:
            started_mono = time.monotonic()
            started_wall = time.time()
            attempt, proc = self._launch_round(
                current_task,
                stage,
                prompt,
                authorized=authorized,
                kind_override=kind_override,
                continue_latest=continue_latest,
            )
            self.proc = proc
            rc = self._observe_round(proc)
            self._verify_writes_stopped(proc)
            self.proc = None
            report = self._wait_report(
                report_stage, attempt["attempt_id"], delegation.REPORT_GRACE_S
            )
            if report is not None:
                self.store.finish_attempt(attempt["attempt_id"], "done")
                return report
            current_task = self.store.get_task(self.task_id)
            continuation = "resume" if current_task.get("session_id") else "continue"
            if self._handle_credential_expiry(
                attempt=attempt,
                proc=proc,
                rc=rc,
                stage=stage,
                recovery_state=recovery_state,
                started_mono=started_mono,
                started_wall=started_wall,
                continuation=continuation,
            ):
                prompt = task_contract.build_credential_recovery_prompt(
                    task_id=self.task_id,
                    stage=report_stage,
                    task_dir=self.store.task_dir(self.task_id),
                    cli_argv=delegation.cli_invocation(),
                )
                authorized = False
                kind_override = "credential_recovery"
                continue_latest = not bool(current_task.get("session_id"))
                continue
            stderr_tail = (getattr(proc, "stderr_tail", "") or "")[-400:]
            detail: dict[str, Any] = {"stage": stage}
            expires_at = attempt.get("credential_expires_at") or getattr(
                proc, "credential_expires_at", None
            )
            if expires_at:
                detail["credential_expires_at"] = expires_at
            if rc not in (0, None):
                detail["exit_code"] = rc
                if stderr_tail:
                    detail["stderr_tail"] = stderr_tail
                raise StageBlocked("agent_failed", detail)
            raise StageBlocked("missing_report", detail)

    # ---- stages -----------------------------------------------------------------

    def _run_free_preflight(self, task: dict[str, Any]) -> str:
        """Record that free mode skipped git preflight, then run the agent."""
        self.store.add_step(
            self.task_id,
            "preflight",
            "preflight_done",
            {"workflow": delegation.FREE_WORKFLOW, "repos": []},
        )
        return "implement"

    def _free_prompt(self, task: dict[str, Any]) -> str:
        """The caller's prompt, unchanged. Free mode does not wrap a coding contract."""
        return Path(task["input_path"]).read_text(encoding="utf-8")

    def _run_free_agent(self, task: dict[str, Any]) -> str:
        """Run one agent round with the caller's prompt. Do not wait for a commit report."""
        recovery_state: dict[str, Any] = {
            "count": 0,
            "consecutive_rapid": 0,
            "previous_expires_at": None,
        }
        prompt = self._free_prompt(task)
        authorized = True
        kind_override: str | None = None
        continue_latest = False
        current_task = task
        while True:
            started_mono = time.monotonic()
            started_wall = time.time()
            attempt, proc = self._launch_round(
                current_task,
                "implement",
                prompt,
                authorized=authorized,
                kind_override=kind_override,
                continue_latest=continue_latest,
            )
            self.proc = proc
            rc = self._observe_round(proc)
            self._verify_writes_stopped(proc)
            self.proc = None
            if rc == 0:
                self.store.finish_attempt(attempt["attempt_id"], "done")
                return "finalize"
            current_task = self.store.get_task(self.task_id)
            continuation = "resume" if current_task.get("session_id") else "continue"
            if self._handle_credential_expiry(
                attempt=attempt,
                proc=proc,
                rc=rc,
                stage="implement",
                recovery_state=recovery_state,
                started_mono=started_mono,
                started_wall=started_wall,
                continuation=continuation,
                extra_detail={"workflow": delegation.FREE_WORKFLOW},
            ):
                prompt = task_contract.build_free_credential_recovery_prompt()
                authorized = False
                kind_override = "credential_recovery"
                continue_latest = not bool(current_task.get("session_id"))
                continue
            self.store.finish_attempt(attempt["attempt_id"], "aborted")
            stderr_tail = (getattr(proc, "stderr_tail", "") or "")[-400:]
            detail: dict[str, Any] = {
                "stage": "implement",
                "exit_code": rc,
                "workflow": delegation.FREE_WORKFLOW,
            }
            expires_at = attempt.get("credential_expires_at") or getattr(
                proc, "credential_expires_at", None
            )
            if expires_at:
                detail["credential_expires_at"] = expires_at
            if stderr_tail:
                detail["stderr_tail"] = stderr_tail
            raise StageBlocked("agent_failed", detail)

    def _run_free_finish(self, task: dict[str, Any]) -> None:
        """Complete a free delegation without checking or creating commits."""
        self.store.mark_terminal(self.task_id, "completed")
        self.store.add_step(
            self.task_id, "finalize", "completed", {"workflow": delegation.FREE_WORKFLOW}
        )
        task_archive.maintain_retention(self.store)
        return None

    # ---- preflight: commit changes that already exist ---------------------------

    def _preflight_repos(self, task: dict[str, Any]) -> list[task_git.RepoInfo]:
        try:
            repos = task_git.discover_repos(Path(task["project_key"]))
            for repo in repos:
                task_git.check_git_operation(repo)
        except SnowError as err:
            raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
        return repos

    @staticmethod
    def _dirty_repos(repos: list[task_git.RepoInfo]) -> list[dict[str, str]]:
        dirty: list[dict[str, str]] = []
        for repo in repos:
            status = task_git.uncommitted_status(Path(repo.repo_path))
            if status:
                dirty.append({"repo": repo.repo_path, "status": status[-2000:]})
        return dirty

    def _open_pending_round(self) -> dict[str, Any] | None:
        """The latest pending-commit round whose Git result is not checked yet."""
        rounds = self.store.steps_for(self.task_id, kind=PENDING_ROUND_STEP)
        if not rounds:
            return None
        latest = rounds[-1]["detail"]
        for step in self.store.steps_for(self.task_id, kind=PENDING_CHECKED_STEP):
            if step["detail"].get("attempt_id") == latest.get("attempt_id"):
                return None
        return latest

    def _close_pending_round(
        self, round_: dict[str, Any], result: str, extra: dict[str, Any] | None = None
    ) -> None:
        self.store.add_step(
            self.task_id,
            "preflight",
            PENDING_CHECKED_STEP,
            {"attempt_id": round_["attempt_id"], "result": result, **(extra or {})},
        )

    def _start_pending_round(
        self,
        task: dict[str, Any],
        repos: list[task_git.RepoInfo],
        dirty: list[dict[str, str]],
    ) -> tuple[dict[str, Any], dict[str, Any], agent_adapters.AgentProcess]:
        """Record the Git baseline, then start a fresh session to commit it.

        The session is not the task session: implementation still starts in
        a new session with the plan attached, on top of these commits.
        """
        self._check_stop()
        baseline = []
        for repo in repos:
            snapshot = task_git.snapshot_repo(Path(repo.repo_path))
            baseline.append(
                {
                    "repo_path": repo.repo_path,
                    "head": snapshot.head,
                    "branch": repo.baseline_branch,
                    "candidate_tree": snapshot.candidate_tree,
                }
            )
        attempt = self.store.create_attempt(self.task_id, "preflight", "pending_commit")
        round_ = {
            "attempt_id": attempt["attempt_id"],
            "repos": baseline,
            "dirty": [item["repo"] for item in dirty],
        }
        self.store.add_step(self.task_id, "preflight", PENDING_ROUND_STEP, round_)
        print(
            f"[worker] {self.task_id} starting preflight pending-commit round"
            f" for {len(dirty)} repo(s)",
            flush=True,
        )
        spec = agent_adapters.AgentStartSpec(
            cwd=Path(task["project_key"]),
            task_dir=self.store.task_dir(self.task_id),
            prompt=task_contract.build_pending_commit_prompt(repos=round_["dirty"]),
            # No report in this round: the token is never registered.
            env=self._agent_env(attempt, secrets.token_hex(16)),
            attach=None,
            selection=model_selection.read_selection(self.store.task_dir(self.task_id)),
        )
        proc = self._adapter().start(spec)
        started = process_start_time(proc.pid) if proc.pid else None
        expires_at = getattr(proc, "credential_expires_at", None)
        self.store.update_attempt(
            attempt["attempt_id"],
            agent_pid=proc.pid,
            agent_started_at=started,
            credential_expires_at=expires_at,
        )
        attempt["agent_pid"] = proc.pid
        attempt["agent_started_at"] = started
        attempt["credential_expires_at"] = expires_at
        return round_, attempt, proc

    def _start_pending_recovery_round(
        self,
        task: dict[str, Any],
        round_: dict[str, Any],
    ) -> tuple[dict[str, Any], agent_adapters.AgentProcess]:
        """Continue an interrupted preflight pending-commit round after credential expiry."""
        self._check_stop()
        attempt = self.store.create_attempt(self.task_id, "preflight", "credential_recovery")
        spec = agent_adapters.AgentStartSpec(
            cwd=Path(task["project_key"]),
            task_dir=self.store.task_dir(self.task_id),
            prompt=task_contract.build_pending_commit_recovery_prompt(repos=round_["dirty"]),
            env=self._agent_env(attempt, secrets.token_hex(16)),
            attach=None,
            selection=model_selection.read_selection(self.store.task_dir(self.task_id)),
        )
        adapter = self._adapter()
        if hasattr(adapter, "continue_latest"):
            proc = adapter.continue_latest(spec)
        else:
            proc = adapter.start(spec)
        started = process_start_time(proc.pid) if proc.pid else None
        expires_at = getattr(proc, "credential_expires_at", None)
        self.store.update_attempt(
            attempt["attempt_id"],
            agent_pid=proc.pid,
            agent_started_at=started,
            credential_expires_at=expires_at,
        )
        attempt["agent_pid"] = proc.pid
        attempt["agent_started_at"] = started
        attempt["credential_expires_at"] = expires_at
        return attempt, proc

    def _run_pending_round(
        self,
        task: dict[str, Any],
        proc: agent_adapters.AgentProcess,
        attempt: dict[str, Any],
        round_: dict[str, Any],
    ) -> None:
        recovery_state: dict[str, Any] = {
            "count": 0,
            "consecutive_rapid": 0,
            "previous_expires_at": None,
        }
        current_proc = proc
        current_attempt = attempt
        started_mono = time.monotonic()
        started_wall = time.time()
        while True:
            self.proc = current_proc
            rc = self._observe_round(current_proc, persist_session=False)
            self._verify_writes_stopped(current_proc)
            self.proc = None
            if rc in (0, None):
                self.store.finish_attempt(current_attempt["attempt_id"], "done")
                self._check_pending_round(
                    round_, session=getattr(current_proc, "session_id", None)
                )
                return
            try:
                recovered = self._handle_credential_expiry(
                    attempt=current_attempt,
                    proc=current_proc,
                    rc=rc,
                    stage="preflight",
                    recovery_state=recovery_state,
                    started_mono=started_mono,
                    started_wall=started_wall,
                    continuation="continue",
                    extra_detail={"round": "pending_commit"},
                )
            except StageBlocked:
                self._close_pending_round(round_, "credential_expired", {"exit_code": rc})
                raise
            if recovered:
                started_mono = time.monotonic()
                started_wall = time.time()
                current_attempt, current_proc = self._start_pending_recovery_round(task, round_)
                continue
            self.store.finish_attempt(current_attempt["attempt_id"], "aborted")
            stderr_tail = (getattr(current_proc, "stderr_tail", "") or "")[-400:]
            detail: dict[str, Any] = {
                "stage": "preflight",
                "round": "pending_commit",
                "exit_code": rc,
            }
            expires_at = current_attempt.get("credential_expires_at") or getattr(
                current_proc, "credential_expires_at", None
            )
            if expires_at:
                detail["credential_expires_at"] = expires_at
            if stderr_tail:
                detail["stderr_tail"] = stderr_tail
            self._close_pending_round(round_, "agent_failed", {"exit_code": rc})
            raise StageBlocked("agent_failed", detail)

    def _resolve_open_round(self, task: dict[str, Any], round_: dict[str, Any]) -> None:
        """Adopt a still-running round of a crashed worker, or check its result."""
        attempt = self.store.active_attempt(self.task_id, "preflight") or self.store.get_attempt(
            round_["attempt_id"]
        )
        pid = attempt.get("agent_pid")
        if attempt["state"] == "active" and pid and (
            process_alive(pid, attempt.get("agent_started_at"))
            or (process_start_time(pid) is None and group_alive(int(pid)))
        ):
            print(
                f"[worker] {self.task_id} adopting live preflight round (pgid {pid})",
                flush=True,
            )
            self._run_pending_round(task, self._adopt(int(pid)), attempt, round_)
            return
        if attempt["state"] == "active":
            self.store.finish_attempt(attempt["attempt_id"], "aborted")
        self._check_pending_round(round_)

    def _check_pending_round(
        self, round_: dict[str, Any], *, session: str | None = None
    ) -> None:
        """Verify committed repositories; record which ones stay dirty.

        A repository that is clean again must have been committed exactly as
        found (see ``task_git.check_pending_commit``); otherwise the task
        blocks with ``pending_commit_mismatch``. Dirty repositories leave the
        round ``still_dirty`` so preflight can try another round.
        """
        commits: list[dict[str, Any]] = []
        still: list[dict[str, str]] = []
        for item in round_["repos"]:
            repo_path = Path(item["repo_path"])
            status = task_git.uncommitted_status(repo_path)
            if status:
                still.append({"repo": item["repo_path"], "status": status[-2000:]})
                continue
            try:
                record = task_git.check_pending_commit(
                    repo_path,
                    baseline_head=item["head"],
                    baseline_branch=item.get("branch"),
                    candidate_tree=item["candidate_tree"],
                )
            except SnowError as err:
                self._close_pending_round(
                    round_, "mismatch", {"message": err.message, **err.details}
                )
                raise StageBlocked(err.code, {"message": err.message, **err.details}) from err
            if record["head"] != record["parent"]:
                commits.append(record)
        extra: dict[str, Any] = {"commits": commits}
        if session:
            extra["session"] = session
        if still:
            extra["repos"] = still
            self._close_pending_round(round_, "still_dirty", extra)
        else:
            self._close_pending_round(round_, "committed", extra)

    def _consecutive_still_dirty_rounds(self) -> int:
        count = 0
        for step in reversed(
            self.store.steps_for(self.task_id, kind=PENDING_CHECKED_STEP)
        ):
            if step["detail"].get("result") == "still_dirty":
                count += 1
            else:
                break
        return count

    def _run_preflight(self, task: dict[str, Any]) -> str | None:
        """Check the project and commit changes that already exist in it.

        Uncommitted changes found here (typically plan documents written
        before delegation) do not block the task: the task's agent commits
        them in a dedicated round, Snow checks the result in Git, then the
        baseline is frozen on top of those commits. Only when the changes
        stay uncommitted after the bounded rounds does the task block as
        ``worktree_not_clean``.
        """
        rounds = self._consecutive_still_dirty_rounds() % MAX_PENDING_COMMIT_ROUNDS
        while True:
            repos = self._preflight_repos(task)
            open_round = self._open_pending_round()
            if open_round is not None:
                # A previous worker started this round; adopt or check it.
                rounds += 1
                self._resolve_open_round(task, open_round)
                continue
            dirty = self._dirty_repos(repos)
            if not dirty:
                break
            if rounds >= MAX_PENDING_COMMIT_ROUNDS:
                shown = ", ".join(item["repo"] for item in dirty[:5])
                raise StageBlocked(
                    "worktree_not_clean",
                    {
                        "message": (
                            f"The agent did not commit the existing changes after {rounds}"
                            f" round(s); repository worktrees still have uncommitted"
                            f" changes: {shown}."
                        ),
                        "repos": dirty,
                    },
                )
            rounds += 1
            round_, attempt, proc = self._start_pending_round(task, repos, dirty)
            self._run_pending_round(task, proc, attempt, round_)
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
        self.store.add_step(
            self.task_id,
            "preflight",
            "preflight_done",
            {"repos": [repo.repo_path for repo in repos]},
        )
        return "implement"

    def _run_implement(self, task: dict[str, Any]) -> str | None:
        self._ensure_ipc()
        _, agent_alive = delegation.attempt_agent_alive(self.store, task)
        if (
            task_ipc.implementation_ready(self.store, self.task_id)
            and not delegation.implementation_invalidated(self.store, self.task_id)
            and not agent_alive
        ):
            return "commit"
        task_dir = self.store.task_dir(self.task_id)
        cli = delegation.cli_invocation()
        prior = self.store.attempts_for(self.task_id, "implement")
        if prior:
            prompt = task_contract.build_missing_report_prompt(
                task_id=self.task_id,
                stage="implemented",
                task_dir=task_dir,
                cli_argv=cli,
            )
            authorized = bool(task.get("resume_granted"))
        else:
            prompt = task_contract.build_implement_prompt(
                task_id=self.task_id,
                input_path=Path(task["input_path"]),
                task_dir=task_dir,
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
        return "commit"

    def _run_commit(self, task: dict[str, Any]) -> str | None:
        if delegation.is_free_workflow(task.get("workflow")):
            return "finalize"
        self._ensure_ipc()
        _, agent_alive = delegation.attempt_agent_alive(self.store, task)
        if self.store.latest_report(self.task_id, "committed") is not None and not agent_alive:
            return "finalize"
        cli = delegation.cli_invocation()
        task_dir = self.store.task_dir(self.task_id)
        prior = self.store.attempts_for(self.task_id, "commit")
        if prior:
            prompt = task_contract.build_missing_report_prompt(
                task_id=self.task_id,
                stage="committed",
                task_dir=task_dir,
                cli_argv=cli,
            )
            authorized = bool(task.get("resume_granted"))
        else:
            prompt = task_contract.build_commit_prompt(
                task_id=self.task_id, task_dir=task_dir, cli_argv=cli
            )
            authorized = True
        # Without a native session (e.g. an envelope agent that only announces
        # one at round end) the commit round starts a fresh session whose only
        # job is to report the remaining commit messages.
        self._agent_round(
            task,
            stage="commit",
            report_stage="committed",
            initial_prompt=prompt,
            initial_authorized=authorized,
        )
        return "finalize"

    def _run_finalize(self, task: dict[str, Any]) -> str | None:
        if delegation.is_free_workflow(task.get("workflow")):
            return self._run_free_finish(task)
        if self.store.latest_report(self.task_id, "committed") is None:
            return "commit"
        done = self._recorded_commits()
        for snapshot in task_ipc.load_accepted_snapshots(self.store, self.task_id):
            if snapshot["changes"] and snapshot["repo_path"] not in done:
                # An interrupted multi-repository commit must finish reporting
                # before completion, while preserving earlier commits.
                return "commit"
        task_ipc.check_commit_workspaces(self.store, self.task_id)
        self.store.mark_terminal(self.task_id, "completed")
        self.store.add_step(self.task_id, "finalize", "completed", {})
        task_archive.maintain_retention(self.store)
        return None

    # ---- stop (pause / cancel / delete) ---------------------------------------------

    def _finish_stop(self, action: str) -> None:
        """Stop this task, roll back its own changes, apply the end state."""
        current = self.store.find_task(self.task_id)
        if current is None:
            return  # deleted concurrently; nothing left to finish
        self._stop_agent()
        if not self._verify_all_agent_groups_stopped():
            self.store.set_blocked(
                self.task_id,
                "stop_verify_failed",
                {"message": "The agent process group could not be confirmed stopped."},
            )
            return
        delegation.complete_stop(self.store, self.task_id, action)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m snow_agent.runtime.worker TASK_ID", file=sys.stderr)
        return 2
    store = TaskStore()
    store.init()
    return Worker(store, argv[1]).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
