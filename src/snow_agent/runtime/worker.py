"""Task worker: one process per active task, owning the agent process group.

The worker claims a task from the queue, holds the project/repository locks
and records every transition in the task store. ``coding`` drives preflight
(where the agent first commits changes already in the worktree), implement,
commit and finalize. ``free`` finishes on process exit or a done report.

Failed executions (agent failures, missing reports, startup errors) converge
into one bounded recovery cycle: the store schedules the next attempt with a
database delay, the worker exits without sleeping on the locks, and once the
budget is spent the task waits in history for a user resume. Persisted
pause/cancel/delete requests share one stop flow: stop the agent groups,
verify writes ended, roll back the task's own uncommitted changes, then apply
the requested end state. Daemon restarts do not touch workers; a dead
worker's task is re-verified and requeued by the daemon, and the next worker
re-attaches to a still-running agent round.
"""

from __future__ import annotations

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
    task_addenda,
    task_archive,
    task_checkpoint,
    task_contract,
    task_delivery,
    task_git,
    task_ipc,
    task_locks,
    task_socket,
)
from ..core.errors import SnowError
from ..core.task_store import TaskStore, now_iso, sha256_hex
from ..core.util import process_start_time
from .worker_addenda import _InstructionRounds
from .worker_pending import (
    MAX_PENDING_COMMIT_ROUNDS,
    _PendingRounds,
)
from .worker_process import POLL_S, AdoptedAgentProcess
from .worker_process import _Locks as _Locks
from .worker_signals import StageBlocked, TaskStopRequested

# Retained name for pickled/persisted references to the stop signal.
from .worker_signals import TaskStopRequested as TaskCancelled  # noqa: F401

LOCK_RETRY_DELAY_S = delegation.env_float("SNOW_WORKER_LOCK_RETRY_S", 5.0)
STOP_VERIFY_TIMEOUT_S = 30.0
# Stages whose attempts own an agent process group.
AGENT_STAGES = ("preflight", "implement", "commit")


class Worker(_PendingRounds, _InstructionRounds):
    """Drives exactly one claimed task through the fixed stages.

    The stage machine is split by concern across modules: ``worker_signals``
    holds the exceptions its stages raise, ``worker_pending`` the mixin with
    the pending-commit rounds of preflight, and ``worker_process`` the locks
    and the adopted-process handle.
    """

    def __init__(self, store: TaskStore, task_id: str) -> None:
        self.store = store
        self.task_id = task_id
        self.locks = _Locks(store, task_id)
        self.ipc: task_ipc.TaskIpcServer | None = None
        self.proc: agent_adapters.AgentProcess | None = None

    # ---- lifecycle -----------------------------------------------------------

    def _note_foreign_holder(self) -> None:
        """Explain on the task who holds the workspace right now.

        Contention against another configuration directory is invisible to
        this store's queue views, so the losing worker records the contended
        lock and the holder identity read from it. Task views probe that lock
        live and name the holder while the task keeps retrying; the next
        successful claim clears the record. A task the user paused, cancelled
        or finished in the meantime is left untouched.
        """
        contention = self.locks.contention
        holder = (contention or {}).get("holder")
        if not task_locks.holder_is_foreign(holder, self.store.base_dir):
            return
        self.store.note_waiting(
            self.task_id,
            task_locks.WORKSPACE_OCCUPIED_REASON,
            {
                "workspace": contention["key"],
                "lock_path": contention["path"],
                "holder": task_locks.holder_public_view(holder),
                "recorded_at": now_iso(),
            },
        )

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
                self._note_foreign_holder()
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
                self._note_foreign_holder()
                self.locks.release()
                return False
            return True
        if task["stage"] == "preflight":
            repos = task_git.discover_repos(Path(task["project_key"]))
            repo_keys = [repo.common_dir for repo in repos]
        else:
            repo_keys = [repo["common_dir"] for repo in self._frozen_repos()]
        if not self.locks.acquire("proj", task["project_key"]):
            self._note_foreign_holder()
            self.locks.release()
            return False
        for key in repo_keys:
            if not self.locks.acquire("repo", key):
                self._note_foreign_holder()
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
        # Losing a queue slot does not make a live process safe to race.
        # Wait only while a previous writer can actually touch this checkout.
        for previous in self.store.blocked_tasks():
            if previous["blocked_reason"] not in (
                "agent_processes_alive", "agent_process_alive", "stop_verify_failed",
            ):
                continue
            if delegation.agent_groups_stopped(self.store, previous):
                continue
            repos = {r["common_dir"] for r in self.store.delivery_targets(self.task_id)}
            if previous["project_key"] == task["project_key"] or any(
                r["common_dir"] in repos
                for r in self.store.delivery_targets(previous["task_id"])
            ):
                self.locks.release()
                return 0
        if not self.store.claim_task(self.task_id, os.getpid(), started_at):
            self.locks.release()
            return 0
        try:
            self._check_stop()  # fresh read: a request may have landed pre-claim
            try:
                task_checkpoint.restore(self.store, self.store.get_task(self.task_id))
            except (SnowError, OSError) as error:
                raise StageBlocked("restore_conflict", {
                    "message": "Saved changes could not be applied safely. Check the checkout"
                    " and saved patches, then resume.",
                    "reason": getattr(error, "code", "patch_unavailable"),
                }) from error
            while True:
                task = self.store.get_task(self.task_id)
                if delegation.task_completed(self.store, self.task_id):
                    return 0
                stage = task["stage"]
                free = delegation.is_free_workflow(task.get("workflow"))
                if stage in ("commit", "finalize") and self._needs_instructions(task):
                    self.store.update_task(self.task_id, stage="implement")
                    continue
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
                if not self._advance_stage(task, next_stage):
                    continue
                print(f"[worker] {self.task_id} stage {stage} -> {next_stage}", flush=True)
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
            message = type(err).__name__
            if not self.store.latest_step(self.task_id, "addendum"):
                message += f": {err}"[:500]
            print(f"[worker] {self.task_id} worker_error: {message}", flush=True)
            self._converge_failure("worker_error", {"message": message})
            return 0
        finally:
            self._teardown()

    def _converge_failure(self, reason: str, detail: dict[str, Any] | None) -> None:
        """One failed execution: bounded retry with backoff, or failed."""
        if delegation.task_completed(self.store, self.task_id):
            return
        task = self.store.get_task(self.task_id)
        # The task must still own its locks when we remove any unfinished work.
        last_try = int(task["attempt_count"]) + 1 >= delegation.MAX_TASK_ATTEMPTS
        if (
            task["state"] == "running" and task["worker_pid"] == os.getpid()
            and not delegation.is_free_workflow(task["workflow"])
            and (last_try or reason in delegation.NON_RETRYABLE_REASONS
                 or reason in delegation.VERIFY_BLOCK_REASONS)
            and reason not in ("agent_processes_alive", "agent_process_alive", "restore_conflict")
            and delegation.agent_groups_stopped(self.store, task)
        ):
            try:
                task_checkpoint.save(self.store, task)
            except Exception as error:  # A checkpoint failure must not wedge the queue.
                detail = {
                    **(detail or {}), "checkpoint_error": getattr(error, "code", "save_failed"),
                }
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
            self.store.socket_path(self.task_id), task_ipc.make_worker_handler(self.store),
            config_dir=self.store.base_dir,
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
        # this worker has just stopped the round it owned, adopted or fresh
        delegation.stop_task_agents(self.store, self.store.get_task(self.task_id), settle=True)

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
            if stage == "implemented" and task_addenda.pending(
                self.store, self.task_id, attempt_id,
            ):
                return None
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
        socket_path = self.ipc.path if self.ipc else self.store.socket_path(self.task_id)
        return {
            "SNOW_TASK_ID": self.task_id,
            "SNOW_TASK_DIR": str(self.store.task_dir(self.task_id)),
            "SNOW_ATTEMPT_ID": attempt["attempt_id"],
            "SNOW_TASK_SOCKET": str(socket_path),
            "SNOW_REPORT_TOKEN": token,
        }

    def _recorded_commits(self) -> dict[str, dict[str, Any]]:
        return {
            step["detail"]["repo"]: step["detail"]
            for step in self.store.steps_for(self.task_id, kind="commit_done")
        }

    # ---- agent rounds -----------------------------------------------------------

    def _advance_model(self, reason: str) -> bool:
        """Consume a configured fallback only after a failed launch or settled round."""
        task_dir = self.store.task_dir(self.task_id)
        choices = model_selection.read_candidates(task_dir)
        if len(choices) < 2:
            return False
        task = self.store.get_task(self.task_id)
        self._check_stop(task)
        if delegation.task_completed(self.store, self.task_id):
            return False
        if task["agent"] in ("zcode", "snow"):
            # These sessions can carry a pinned plan or a pending model request.
            self.store.update_task(self.task_id, session_id=None)
        if task["agent"] == "zcode":
            (task_dir / "zcode-model.json").unlink(missing_ok=True)
        model_selection.write_selection(task_dir, choices[1], choices[2:])
        self.store.add_step(self.task_id, task["stage"], "model_fallback", {
            "reason": reason, "from": choices[0].to_json(), "to": choices[1].to_json(),
        })
        return True

    def _start_agent(
        self, spec: agent_adapters.AgentStartSpec, session_id: str | None = None,
        continue_latest: bool = False,
    ) -> agent_adapters.AgentProcess:
        adapter = self._adapter()
        while True:
            self._check_stop()
            spec.selection = model_selection.read_selection(spec.task_dir)
            try:
                if session_id:
                    return adapter.resume(session_id, spec)
                if continue_latest and hasattr(adapter, "continue_latest"):
                    return adapter.continue_latest(spec)
                return adapter.start(spec)
            except SnowError as err:
                if err.code not in {
                    "agent_model_invalid", "agent_model_unavailable", "model_unknown",
                    "model_unavailable", "model_not_in_catalog", "agent_account_unavailable",
                } or not self._advance_model(err.code):
                    raise
                if session_id:
                    session_id = self.store.get_task(self.task_id).get("session_id")
                continue_latest = False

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
        mode = agent_adapters.append_mode(task["agent"]) if stage == "implement" else None
        if kind_override is None:
            active, agent_alive = delegation.attempt_agent_alive(self.store, task)
            if active is not None and agent_alive:
                print(
                    f"[worker] {self.task_id} adopting live {stage} round"
                    f" (pgid {active['agent_pid']})",
                    flush=True,
                )
                adopted = self._adopt(int(active["agent_pid"]))
                if mode == "steer":
                    adopted.steer_socket = task_socket.steer_path(active["attempt_id"])
                return active, adopted
            if active is not None:
                self.store.finish_attempt(active["attempt_id"], "aborted")
        seq, previous = 0, None
        if mode:
            prompt, seq, previous = self._instruction_prompt(task, prompt)
        if previous:
            kind = "addendum"
            continue_latest = False
        elif kind_override is not None:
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
            prompt=task_contract.append_report_notice(prompt, task, stage, self.store),
            env=self._agent_env(attempt, token),
            steer_socket=task_socket.steer_path(attempt["attempt_id"]) if mode == "steer" else None,
            attach=Path(task["input_path"]) if task.get("input_path") else None,
        )
        session_id = task.get("session_id") if use_task_session else None
        proc = self._start_agent(spec, session_id, continue_latest)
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
        if seq:
            self._record_instructions(attempt, seq, previous, session_id, proc)
        return attempt, proc

    def _diagnostic_tail(self, proc: agent_adapters.AgentProcess) -> str:
        # Native CLIs can quote arbitrary prompt fragments in diagnostics.
        if self.store.latest_step(self.task_id, "addendum"):
            return ""
        return (getattr(proc, "stderr_tail", "") or "")[-400:]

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
        stderr_tail = self._diagnostic_tail(proc)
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
        self, proc: agent_adapters.AgentProcess, attempt: dict[str, Any],
        *, persist_session: bool = True,
    ) -> int | None:
        """Wait for the round to end and check for stop requests.

        ``persist_session`` is False for the preflight pending-commit round,
        whose session must not become the task session.
        """
        mode = None
        if persist_session and attempt["stage"] == "implement":
            mode = agent_adapters.append_mode(self.store.get_task(self.task_id)["agent"])
        turn_failed = False
        while True:
            self._check_stop()
            if delegation.task_completed(self.store, self.task_id):
                proc.stop()
                return 0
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
                return (rc or 1) if turn_failed else rc
            if mode:
                self._deliver_instructions(proc, attempt, mode)
            time.sleep(POLL_S)

    def _finish_round(
        self, proc: agent_adapters.AgentProcess, attempt: dict[str, Any],
        *, pending: dict[str, Any] | None = None,
    ) -> int | None:
        """Settle the process group before reporting a native startup blocker."""
        self.proc = proc
        if pending is None and attempt["stage"] == "implement":
            rc = self._observe_with_instructions(proc, attempt)
        else:
            rc = self._observe_round(proc, attempt, persist_session=pending is None)
        self._verify_writes_stopped(proc)
        self.proc = None
        if error := proc.startup_error:
            self.store.finish_attempt(attempt["attempt_id"], "aborted")
            if pending is not None:
                self._close_pending_round(pending, error.code, {"exit_code": rc})
            raise StageBlocked(error.code, {
                "stage": attempt["stage"], "exit_code": rc, "message": error.message,
            })
        return rc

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
            rc, restart = self._finish_instruction_round(proc, attempt)
            if restart:
                current_task = self.store.get_task(self.task_id)
                kind_override, continue_latest = "addendum", False
                continue
            report = self._wait_report(
                report_stage, attempt["attempt_id"], delegation.REPORT_GRACE_S
            )
            if self._restart_for_instructions(attempt):
                current_task = self.store.get_task(self.task_id)
                kind_override, continue_latest = "addendum", False
                continue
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
            if rc and rc > 0 and self._advance_model("agent_failed"):
                self.store.finish_attempt(attempt["attempt_id"], "aborted")
                current_task = self.store.get_task(self.task_id)
                prompt = initial_prompt
                kind_override = "model_fallback"
                continue_latest = False
                continue
            stderr_tail = self._diagnostic_tail(proc)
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
        initial_prompt = self._free_prompt(task)
        prompt = initial_prompt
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
            rc, restart = self._finish_instruction_round(proc, attempt)
            if restart:
                current_task = self.store.get_task(self.task_id)
                kind_override, continue_latest = "addendum", False
                continue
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
            if rc and rc > 0 and self._advance_model("agent_failed"):
                current_task = self.store.get_task(self.task_id)
                prompt = initial_prompt
                kind_override = "model_fallback"
                continue_latest = False
                continue
            stderr_tail = self._diagnostic_tail(proc)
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

    def _run_preflight(self, task: dict[str, Any]) -> str | None:
        """Check the project and commit changes that already exist in it.

        Uncommitted changes found here (typically plan documents written
        before delegation) do not block the task: the task's agent commits
        them in a dedicated round, Snow checks the result in Git, then the
        baseline is frozen on top of those commits. Only when the changes
        stay uncommitted after the bounded rounds does the task block as
        ``worktree_not_clean``. A directory that is not a git worktree still
        fails as ``project_not_git`` before any delivery-branch check.
        """
        rounds = self._consecutive_still_dirty_rounds() % MAX_PENDING_COMMIT_ROUNDS
        while True:
            repos = self._preflight_repos(task)
            # Discovery succeeded, so a missing target is a real gap. Report it
            # before a pending-commit or implementation agent starts.
            task_delivery.require_bound(self.store, task)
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
            if self._run_pending_round(task, proc, attempt, round_):
                rounds -= 1  # candidate failures do not consume the dirty-round budget
        repos = task_delivery.catch_up(self.store, task, repos)
        for repo in repos:
            if not self.locks.acquire("repo", repo.common_dir):
                self._note_foreign_holder()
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
        task_delivery.require_bound(self.store, task)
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
        task_delivery.land(self.store, task)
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
