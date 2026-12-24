"""Add instruction snapshots to implementation rounds and deliver live updates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import agent_adapters, task_addenda, task_contract, task_ipc
from ..core.errors import SnowError
from ..core.task_policy import is_free_workflow
from ..core.task_store import TaskStore
from .worker_signals import AddendumRound, StageBlocked


class _InstructionRounds:
    store: TaskStore
    task_id: str

    def _advance_stage(self, task: dict[str, Any], stage: str) -> bool:
        if stage == "finalize" and is_free_workflow(task["workflow"]):
            # No report prevents a concurrent append between free exit and finalize.
            with self.store.transaction() as tx:
                attempts = tx.attempts_for(self.task_id, "implement")
                if task_addenda.pending(
                    tx, self.task_id, task_addenda.latest_attempt_id(attempts),
                ):
                    if task["stage"] != "implement":
                        tx.update_task(self.task_id, stage="implement")
                    return False
                tx.set_stage(self.task_id, stage)
        else:
            self.store.set_stage(self.task_id, stage)
        return True

    def _needs_instructions(self, task: dict[str, Any]) -> bool:
        if not agent_adapters.append_mode(task["agent"]):
            return False
        if is_free_workflow(task["workflow"]):
            attempts = self.store.attempts_for(self.task_id, "implement")
            return bool(task_addenda.pending(
                self.store, self.task_id, task_addenda.latest_attempt_id(attempts),
            ))
        return (bool(self.store.latest_step(self.task_id, "addendum"))
                and not task_ipc.implementation_ready(self.store, self.task_id))

    def _instruction_prompt(
        self, task: dict[str, Any], prompt: str,
    ) -> tuple[str, int, str | None]:
        entries = self.store.steps_for(self.task_id, kind="addendum")
        if not entries:
            return prompt, 0, None
        instructions = [
            (s["detail"]["seq"], task_addenda.read_text(self.store, self.task_id, s["detail"]))
            for s in entries
        ]
        seq = instructions[-1][0]
        prior = task_addenda.latest_attempt_id(self.store.attempts_for(self.task_id, "implement"))
        applied = task_addenda.applied_seq(
            self.store.steps_for(self.task_id, kind="addendum_applied"), prior,
        )
        if applied < seq:
            if is_free_workflow(task["workflow"]):
                prompt = task_contract.build_free_addendum_prompt(self._free_prompt(task))
            else:
                prompt = task_contract.build_addendum_prompt(
                    task_id=self.task_id, input_path=Path(task["input_path"]),
                    cli_argv=task_contract.cli_invocation(),
                )
        return task_contract.append_instructions(prompt, instructions), seq, (
            prior if applied < seq else None
        )

    def _record_instructions(
        self, attempt: dict[str, Any], seq: int, previous: str | None,
        session_id: str | None, proc: agent_adapters.AgentProcess,
    ) -> None:
        if previous:
            self.store.add_step(self.task_id, "implement", "addendum_round", {
                "interrupted_attempt_id": previous, "attempt_id": attempt["attempt_id"],
                "seq": seq, "continuation": "resume" if session_id else "start",
            })
        # agent run --session can resume a saved request without reading stdin.
        # Such a round still owes live delivery of the instructions.
        if getattr(proc, "prompt_delivered", True):
            task_addenda.record_applied(self.store, attempt, seq, "prompt")

    def _deliver_instructions(
        self, proc: agent_adapters.AgentProcess, attempt: dict[str, Any], mode: str,
    ) -> None:
        entries = task_addenda.pending(self.store, self.task_id, attempt["attempt_id"])
        if not entries:
            return
        if mode == "interrupt":
            task = self.store.get_task(self.task_id)
            if proc.pid and not task.get("session_id"):
                session = agent_adapters.running_session(
                    task["agent"], proc.pid, Path(task["project_key"]),
                )
                if session:
                    self.store.update_task(self.task_id, session_id=session)
            raise AddendumRound
        for entry in entries:
            text = task_addenda.read_text(self.store, self.task_id, entry)
            if not proc.steer(task_contract.build_steer_text(text)):
                break
            task_addenda.record_applied(self.store, attempt, entry["seq"], "steer")

    def _finish_instruction_round(
        self, proc: agent_adapters.AgentProcess, attempt: dict[str, Any],
    ) -> tuple[int | None, bool]:
        try:
            rc = self._finish_round(proc, attempt)
        except AddendumRound:
            return None, True
        return rc, self._restart_for_instructions(attempt)

    def _restart_for_instructions(self, attempt: dict[str, Any]) -> bool:
        if attempt["stage"] != "implement" or not task_addenda.pending(
            self.store, self.task_id, attempt["attempt_id"],
        ):
            return False
        self.store.finish_attempt(attempt["attempt_id"], "aborted")
        return True

    def _observe_with_instructions(
        self, proc: agent_adapters.AgentProcess, attempt: dict[str, Any],
    ) -> int | None:
        try:
            return self._observe_round(proc, attempt)
        except (AddendumRound, SnowError):
            self._stop_agent()
            if not self._verify_all_agent_groups_stopped():
                raise StageBlocked("agent_processes_alive", {"pgid": proc.pgid}) from None
            self.proc = None
            self.store.finish_attempt(attempt["attempt_id"], "aborted")
            raise
