"""The pending-commit rounds of the coding worker.

Preflight starts with a worktree that may already hold uncommitted changes
the task does not own (a plan document, earlier edits). Before implementation
the worker runs bounded rounds in which the agent commits exactly what is
there, in a session of its own: each round records the Git baseline as a task
step, is verified afterwards against that baseline (a repository that is
clean again must have been committed as found) and is closed as ``committed``,
``still_dirty`` (another round may follow, up to ``MAX_PENDING_COMMIT_ROUNDS``
consecutive ones), ``mismatch`` or ``agent_failed``. A round interrupted by a
crashed worker is adopted or checked on the next run; one interrupted by
credential expiry continues through a recovery round.
"""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Any

from ..core import agent_adapters, model_selection, task_contract, task_git
from ..core.errors import SnowError
from ..core.util import group_alive, process_alive, process_start_time
from .worker_signals import StageBlocked

MAX_PENDING_COMMIT_ROUNDS = 2
PENDING_ROUND_STEP = "pending_commit_round"
PENDING_CHECKED_STEP = "pending_commit_checked"


class _PendingRounds:
    """Pending-commit rounds; a mixin of the worker's stage machine.

    The methods share the host worker's ``store``, ``task_id`` and ``proc``
    and use its round helpers (``_agent_env``, ``_adapter``, ``_adopt``,
    ``_check_stop``, ``_handle_credential_expiry``, ``_observe_round``,
    ``_verify_writes_stopped``); the worker's preflight and implement stages
    call back into ``_preflight_repos``, ``_dirty_repos``,
    ``_open_pending_round``, ``_start_pending_round``, ``_run_pending_round``,
    ``_resolve_open_round`` and ``_consecutive_still_dirty_rounds``.
    """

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
