"""Goal loop orchestration: checks, the isolated reviewer and the runner.

This module turns one :class:`~snow_agent.core.agent_goal.GoalStateMachine`
into a live event stream. The worker phase drives the caller's own
:class:`~snow_agent.core.agent_loop.AgentSession` turn (so history and
persistence behave exactly like a normal turn); the verification phase runs
the deterministic ``--check`` commands on a dedicated
:class:`~snow_agent.core.agent_shell.BashTool` process-group executor and,
unless disabled or short-circuited by failed checks, one independent
read-only reviewer round in a throwaway session whose tools are restricted
to Glob / Grep / Read and whose conversation never joins the worker's
history or the session store. Budgets and the pause request are observed at
every phase boundary; an interruption kills the in-flight subprocess group
or reviewer request first and then converges to ``paused``.

The runner never persists turns itself: the caller injects a
``persist_turn(user_text, TurnFinished)`` hook (the chat session's per-turn
commit, or the service's controller commit).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from .agent_background import format_background_notification
from .agent_events import ModelRecoveryWait, TurnCancelled, TurnFailed, TurnFinished
from .agent_goal import (
    CHECK_EXCERPT_BYTES,
    REVIEW_FALLBACK_VERDICT,
    ROUND_PREVIEW_BYTES,
    STOP_MAX_DURATION,
    STOP_MAX_ROUNDS,
    STOP_MAX_STALLS,
    STOP_REVIEWER_BLOCKED,
    STOP_REVIEWER_FAILED,
    STOP_STEERING_AT_BUDGET,
    STOP_TURN_FAILED,
    STOP_USER_INTERRUPTED,
    CheckOutcome,
    GoalCheckFinished,
    GoalCheckStarted,
    GoalEvent,
    GoalReviewFinished,
    GoalReviewStarted,
    GoalRoundRecord,
    GoalRoundStarted,
    GoalStarted,
    GoalStateChanged,
    GoalStateMachine,
    GoalWorkerEvent,
    ReviewVerdict,
    build_initial_goal_prompt,
    build_next_round_prompt,
    build_reviewer_fix_prompt,
    build_reviewer_prompt,
    clip_head_tail,
    compute_failure_fingerprint,
    is_round_stalled,
    parse_review_verdict,
)
from .agent_shell import BashTool
from .agent_tools import FileChange, WorkspaceTools
from .errors import SnowError
from .logutil import log_event

#: Wall-clock cap of the git workspace-change probe (seconds).
_GIT_HINT_TIMEOUT = 2
#: Cap of the tracked git hint text (UTF-8 bytes).
_GIT_HINT_BYTES = 2048
#: Reviewer tools: strictly read-only.
REVIEWER_ALLOWED_TOOLS = ("Glob", "Grep", "Read")

REVIEWER_PRIMER = (
    "You are an independent read-only reviewer for an iterative coding goal."
    " You only have Glob, Grep and Read; verify claims in the workspace"
    " files yourself and reply with exactly the requested JSON object."
)


class _GoalInterrupted(Exception):
    """The reviewer turn was cancelled; the goal converges to paused."""


class _ReviewerTurnFailed(Exception):
    """The reviewer turn failed; carries the loop's terminal failure code."""

    def __init__(self, code: str, message: str, next_steps: tuple[str, ...]) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.next_steps = next_steps


def _files_payload(files: tuple[FileChange, ...]) -> list[dict[str, str]]:
    return [{"path": item.path, "change": item.change} for item in files]


class ReadOnlyAgentTools:
    """Glob / Grep / Read only: every other tool is refused, never executed.

    Wraps its own private :class:`WorkspaceTools` so the reviewer cannot see
    the worker's change ledger; ``changed_files`` is always empty and
    ``interrupt`` is a no-op (the reviewer owns no subprocesses).
    """

    def __init__(self, root: Path) -> None:
        self._workspace = WorkspaceTools(root)

    @property
    def root(self) -> Path:
        return self._workspace.root

    def schemas(self) -> list[dict]:
        return [
            schema
            for schema in self._workspace.schemas()
            if schema.get("name") in REVIEWER_ALLOWED_TOOLS
        ]

    def execute(self, name: str, params: dict) -> dict:
        if not isinstance(name, str) or name not in REVIEWER_ALLOWED_TOOLS:
            return {
                "ok": False,
                "error": {
                    "code": "tool_not_allowed",
                    "message": "Reviewer is read-only and may only call"
                    " Glob, Grep or Read.",
                },
            }
        return self._workspace.execute(name, params)

    def changed_files(self) -> tuple:
        return ()

    def interrupt(self) -> None:
        pass


# ---- deterministic checks ---------------------------------------------------------


def _check_outcome(command: str, envelope: dict[str, Any], duration_ms: int) -> CheckOutcome:
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    exit_code = data.get("exit_code")
    timed_out = bool(data.get("timed_out"))
    passed = exit_code == 0 and not timed_out
    stdout, out_clipped = clip_head_tail(str(data.get("stdout", "")), CHECK_EXCERPT_BYTES)
    stderr, err_clipped = clip_head_tail(str(data.get("stderr", "")), CHECK_EXCERPT_BYTES)
    return CheckOutcome(
        command=command,
        exit_code=exit_code if isinstance(exit_code, int) else None,
        timed_out=timed_out,
        passed=passed,
        duration_ms=duration_ms,
        stdout_excerpt=stdout,
        stderr_excerpt=stderr,
        truncated=out_clipped or err_clipped,
    )


async def run_goal_check(
    *, bash: BashTool, command: str, timeout: int, cancel_event: asyncio.Event
) -> CheckOutcome | None:
    """Run one check command; ``None`` when the goal was interrupted.

    The command runs on a worker thread; an interrupt request terminates the
    process group via ``BashTool.interrupt()`` and the call is awaited to its
    own bounded return before the result is discarded. A cancellation of the
    caller (the runner torn down with its event loop) kills the group too:
    the loop joins the worker thread on shutdown, so the command must never
    outlive the cancellation.
    """
    started = time.monotonic()
    task = asyncio.create_task(
        asyncio.to_thread(bash.execute, {"command": command, "timeout": timeout})
    )
    waiter = asyncio.create_task(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {task, waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        if task not in done:
            bash.interrupt()
            await task
            return None
    except asyncio.CancelledError:
        bash.interrupt()
        raise
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
    duration_ms = int((time.monotonic() - started) * 1000)
    return _check_outcome(command, task.result(), duration_ms)


def git_change_hint_sync(root: Path) -> str:
    """A cheap workspace-change fingerprint (git status + diff stat tail)."""
    bash = BashTool(root)
    result = bash.execute(
        {
            "command": "git status --porcelain 2>/dev/null | head -100;"
            " git diff --stat 2>/dev/null | tail -10",
            "timeout": _GIT_HINT_TIMEOUT,
        }
    )
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    text = str(data.get("stdout", ""))
    return text.encode("utf-8")[-_GIT_HINT_BYTES:].decode("utf-8", errors="ignore")


# ---- reviewer round -----------------------------------------------------------------


async def _review_turn_reply(
    session: Any, prompt: str, api_key: str, observe: Callable[[Any], None] | None
) -> str:
    """One reviewer turn reduced to its final reply; failures raise."""
    reply: str | None = None
    async for event in session.run_turn(prompt, api_key):
        if observe is not None:
            observe(event)
        if isinstance(event, TurnFinished):
            reply = event.reply
        elif isinstance(event, TurnFailed):
            raise _ReviewerTurnFailed(event.code, event.message, tuple(event.next_steps or ()))
        elif isinstance(event, TurnCancelled):
            raise _GoalInterrupted()
    if reply is None:
        raise _ReviewerTurnFailed(
            "model_stream_interrupted",
            "The reviewer stream ended without a final answer.",
            ("Retry the goal; if it persists, switch models.",),
        )
    return reply


async def run_goal_review(
    *, session: Any, api_key: str, prompt: str, observe: Callable[[Any], None] | None = None
) -> ReviewVerdict:
    """One isolated reviewer round: parse, repair once, fail closed."""
    reply = await _review_turn_reply(session, prompt, api_key, observe)
    verdict = parse_review_verdict(reply)
    if verdict is None:
        reply = await _review_turn_reply(session, build_reviewer_fix_prompt(), api_key, observe)
        verdict = parse_review_verdict(reply)
    if verdict is None:
        verdict = REVIEW_FALLBACK_VERDICT
    return verdict


# ---- runner ---------------------------------------------------------------------------


class GoalRunner:
    """Drives one continuous goal run: worker rounds, checks, reviewer.

    One runner instance serves one start or resume; the caller keeps the
    state machine across pause/resume and builds a fresh runner per run.
    ``reviewer_factory()`` must return ``(session, api_key)`` when the
    criteria enable the reviewer. ``request_pause`` is safe to call from any
    thread and lands the goal in ``paused`` with the given reason. A model
    response has no time limit: the duration budget is enforced by
    :meth:`_stop_at_duration_limit`, which pauses the goal whatever is in
    flight once the active time is spent.
    """

    def __init__(
        self,
        *,
        machine: GoalStateMachine,
        worker_session: Any,
        worker_api_key: str,
        workspace_root: Path,
        reviewer_factory: Callable[[], tuple[Any, str]] | None,
        persist_turn: Callable[[str, TurnFinished], None] | None = None,
        worker_turn: Callable[..., AsyncIterator[Any]] | None = None,
        pending_prompt: Callable[[], str | None] | None = None,
    ) -> None:
        self._machine = machine
        self._worker = worker_session
        self._worker_key = worker_api_key
        self._root = workspace_root
        self._reviewer_factory = reviewer_factory
        self._persist_turn = persist_turn
        self._worker_turn = worker_turn if worker_turn is not None else worker_session.run_turn
        self._pending_prompt = pending_prompt if pending_prompt is not None else lambda: None
        self._model_waiting = False
        self._clock_changed = asyncio.Event()
        self._cancel_event = asyncio.Event()
        self._pause_reason = STOP_USER_INTERRUPTED
        self._active_cancel: Callable[[], None] | None = None
        self._git_before: str | None = None
        self._round_started_at: float | None = None
        self._reviewer_verdict: ReviewVerdict | None = None
        self._round_goal_progress = False
        self._round_worker_stall: str | None = None
        self.last_error: SnowError | None = None

    # ---- pause control -------------------------------------------------------------

    @property
    def pause_requested(self) -> bool:
        return self._cancel_event.is_set()

    def request_pause(self, reason: str = STOP_USER_INTERRUPTED) -> None:
        """Interrupt the in-flight worker / check / reviewer (thread-safe).

        The worker session's cancel is always invoked too: an idle session
        drops it, a streaming turn ends cancelled immediately.
        """
        self._pause_reason = reason
        self._cancel_event.set()
        active = self._active_cancel
        if active is not None:
            try:
                active()
            except Exception:  # noqa: BLE001 - pausing must never raise
                pass
        cancel = getattr(self._worker, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001 - pausing must never raise
                pass

    async def _stop_at_duration_limit(self) -> None:
        """Pause the goal with ``STOP_MAX_DURATION`` once its active budget is spent.

        The machine's clock only advances while the goal runs, so sleeping the
        remaining budget covers this run: a pause ends the run and a resume
        builds a fresh runner with the then-remaining budget. The pause lands
        on whatever is in flight at that moment: a worker response, a check
        or the reviewer.
        """
        while True:
            self._clock_changed.clear()
            if self._model_waiting:
                await self._clock_changed.wait()
                continue
            remaining = self._machine.remaining_seconds()
            if remaining <= 0:
                self.request_pause(STOP_MAX_DURATION)
                return
            try:
                await asyncio.wait_for(self._clock_changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass

    def _observe_model_wait(self, event: Any) -> None:
        if isinstance(event, ModelRecoveryWait):
            self._model_waiting = event.recovery is not None
            self._machine.set_model_waiting(self._model_waiting)
            self._clock_changed.set()

    def _round_duration_ms(self) -> int:
        if self._round_started_at is None:
            return 0
        return int((time.monotonic() - self._round_started_at) * 1000)

    # ---- main loop -------------------------------------------------------------------

    async def run(self, mode: str = "round") -> AsyncIterator[GoalEvent]:
        """Yield goal events until the machine reaches a terminal state.

        ``mode`` is ``"round"`` for a fresh start or a resume that begins a
        new worker round, or ``"verify"`` to re-run the interrupted round's
        verification (resume while paused mid-verify without intervention).
        """
        machine = self._machine
        yield GoalStarted(machine.snapshot())
        log_event(
            "agent_goal_start",
            goal_id=machine.goal_id,
            rounds=machine.budget.max_rounds,
            stalls=machine.budget.max_stalls,
            duration_s=machine.budget.max_duration_seconds,
            check_count=len(machine.criteria.checks),
            reviewer=machine.criteria.reviewer,
        )
        first = mode == "verify"
        duration_limit = asyncio.create_task(self._stop_at_duration_limit())
        try:
            while True:
                if not first:
                    if machine.remaining_seconds() <= 0:
                        machine.pause(STOP_MAX_DURATION)
                        break
                    self._git_before = await asyncio.to_thread(
                        git_change_hint_sync, self._root
                    )
                    pending = self._pending_prompt()
                    steering = machine.take_steering() if pending is None else ()
                    yield GoalRoundStarted(
                        machine.current_round, machine.budget.max_rounds, steering
                    )
                    prompt = self._round_prompt(steering) if pending is None else pending
                    async for event in self._worker_phase(prompt, recovering=pending is not None):
                        yield event
                    if machine.status != "verifying":
                        break  # paused on a failed or cancelled worker turn
                else:
                    first = False
                    bg = getattr(self._worker, "background", None)
                    if bg is not None and (bg.has_running or bg.has_pending_deliveries):
                        machine.status = "working"
                        machine.verify_phase = None
                        async for event in self._drain_worker_background():
                            yield event
                        if machine.status != "verifying":
                            break
                rounds_before = len(machine.rounds)
                async for event in self._verify_phase(machine.current_round):
                    yield event
                record = machine.rounds[-1] if len(machine.rounds) > rounds_before else None
                if record is not None:
                    log_event(
                        "agent_goal_round_end",
                        goal_id=machine.goal_id,
                        round_no=record.round_no,
                        files_count=len(record.files),
                        checks_passed=record.passed_checks,
                        review_verdict=record.review.verdict if record.review else None,
                        stalled=record.stalled,
                        goal_progress=record.goal_progress,
                        consecutive_stalls=machine.consecutive_stalls,
                        duration_ms=record.duration_ms,
                    )
                if machine.status in ("paused", "achieved"):
                    break
                if self._cancel_event.is_set():
                    # Requested after the last check / review, where no step
                    # was active to interrupt: still stop before the next round.
                    machine.pause(self._pause_reason)
                    break
                if machine.consecutive_stalls >= machine.budget.max_stalls:
                    machine.pause(STOP_MAX_STALLS)
                    break
                if machine.completed_rounds >= machine.budget.max_rounds:
                    machine.pause(
                        STOP_STEERING_AT_BUDGET
                        if machine.pending_steering
                        else STOP_MAX_ROUNDS
                    )
                    break
                if machine.remaining_seconds() <= 0:
                    machine.pause(STOP_MAX_DURATION)
                    break
                machine.advance_round()
        finally:
            # Cancelling the watchdog cancels the sleep it waits on, so it can
            # no longer request the pause and needs no await.
            duration_limit.cancel()
            log_event(
                "agent_goal_end",
                goal_id=machine.goal_id,
                status=machine.status,
                stop_reason=machine.stop_reason,
                rounds_completed=machine.completed_rounds,
                elapsed_ms=int(machine.active_elapsed() * 1000),
            )
        yield GoalStateChanged(machine.snapshot())

    # ---- phases ----------------------------------------------------------------------

    def _round_prompt(self, steering: tuple[str, ...]) -> str:
        machine = self._machine
        if machine.current_round <= 1:
            return build_initial_goal_prompt(machine.objective, machine.criteria, machine.budget)
        previous = machine.rounds[-1] if machine.rounds else None
        return build_next_round_prompt(
            objective=machine.objective,
            round_no=machine.current_round,
            budget=machine.budget,
            steering=steering,
            checks=previous.checks if previous is not None else (),
            review=previous.review if previous is not None else None,
        )

    def _merge_staged_files(
        self, existing: tuple[FileChange, ...], incoming: tuple[FileChange, ...]
    ) -> tuple[FileChange, ...]:
        known = {item.path for item in existing}
        merged = list(existing)
        for item in incoming:
            if item.path not in known:
                merged.append(item)
                known.add(item.path)
        return tuple(merged)

    async def _run_one_worker_turn(
        self,
        prompt: str,
        *,
        initial_notifications: tuple[Any, ...] = (),
    ) -> AsyncIterator[GoalEvent]:
        """Run one worker turn; sets ``self._last_worker_ok``."""
        machine = self._machine
        self._last_worker_ok = False
        if self._cancel_event.is_set():
            machine.pause(self._pause_reason)
            return
        terminal: Any = None
        terminal_seen = False
        before_insights = getattr(
            getattr(self._worker, "progress_snapshot", None), "goal_insights", 0
        )
        stream = (
            self._worker_turn(
                prompt, self._worker_key, initial_notifications=initial_notifications
            )
            if initial_notifications
            else self._worker_turn(prompt, self._worker_key)
        )
        async for event in stream:
            self._observe_model_wait(event)
            if isinstance(event, TurnFinished):
                preview, _clipped = clip_head_tail(event.reply or "", ROUND_PREVIEW_BYTES)
                merged_files = self._merge_staged_files(
                    machine.staged_files, tuple(event.files)
                )
                machine.stage_worker_result(preview, merged_files)
            yield GoalWorkerEvent(machine.current_round, event)
            if isinstance(event, TurnFinished):
                if self._persist_turn is not None:
                    self._persist_turn(prompt, event)
            if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
                terminal = event
                terminal_seen = True
        after_insights = getattr(
            getattr(self._worker, "progress_snapshot", None), "goal_insights", 0
        )
        track = getattr(self._worker, "goal_track", None)
        if after_insights > before_insights or (
            track is not None and getattr(track, "turn_insights", 0) > 0
        ):
            self._round_goal_progress = True
        if isinstance(terminal, TurnFailed) and terminal.stall_reason:
            # A stalled worker still enters verification so checks and reviewer
            # can decide whether the goal can be delivered or what is still missing.
            self._round_worker_stall = terminal.stall_reason
            stall_summary = (
                track.stalled_preview(terminal.stall_reason)
                if track is not None and callable(getattr(track, "stalled_preview", None))
                else f"[Worker stalled: {terminal.stall_reason}; paired results retained]"
            )
            combined = (
                f"{machine.staged_reply_preview}\n\n{stall_summary}"
                if machine.staged_reply_preview
                else stall_summary
            )
            preview, _clipped = clip_head_tail(combined, ROUND_PREVIEW_BYTES)
            merged_files = self._merge_staged_files(machine.staged_files, tuple(terminal.files))
            machine.stage_worker_result(preview, merged_files)
            self._last_worker_ok = True
        elif isinstance(terminal, TurnFailed):
            machine.pause(STOP_TURN_FAILED)
            self.last_error = SnowError(
                terminal.code,
                terminal.message,
                next_steps=tuple(terminal.next_steps or ()),
                details={
                    "files": _files_payload(tuple(terminal.files)),
                    **({"recovery": terminal.recovery.public()} if terminal.recovery else {}),
                },
            )
        elif isinstance(terminal, TurnCancelled):
            machine.merge_external_files(tuple(terminal.files))
            machine.pause(self._pause_reason)
        elif not terminal_seen:
            # No terminal event at all: treat like an interrupted stream so
            # the round can never silently count as a finished worker turn.
            machine.pause(STOP_TURN_FAILED)
            self.last_error = SnowError(
                "model_stream_interrupted",
                "The worker turn ended without a terminal event.",
                next_steps=("Resume the goal; if it persists, switch models.",),
            )
        else:
            self._last_worker_ok = True

    async def _drain_worker_background(self) -> AsyncIterator[GoalEvent]:
        """Wait for and deliver all background work before verification."""
        machine = self._machine
        bg = getattr(self._worker, "background", None)
        while bg is not None and (bg.has_running or bg.has_pending_deliveries):
            if self._cancel_event.is_set():
                machine.pause(self._pause_reason)
                return
            remaining = machine.remaining_seconds()
            if remaining <= 0:
                machine.pause(STOP_MAX_DURATION)
                return
            notif = bg.pop_next_delivery()
            if notif is not None:
                notif_text = format_background_notification(notif)
                async for event in self._run_one_worker_turn(
                    notif_text, initial_notifications=(notif,)
                ):
                    yield event
                if not self._last_worker_ok:
                    return
                continue
            await bg.wait_for_change(
                cancel_event=self._cancel_event,
                timeout=max(0.05, remaining),
            )
        if self._cancel_event.is_set():
            machine.pause(self._pause_reason)
            return
        machine.begin_verify("checks")

    async def _worker_phase(
        self, prompt: str, *, recovering: bool = False
    ) -> AsyncIterator[GoalEvent]:
        """One worker round (plus background continuations); pauses on fail/cancel."""
        machine = self._machine
        if self._cancel_event.is_set():
            # The pause landed between steps: nothing was active to interrupt
            # and an idle session drops cancel(), so honor it here instead of
            # letting the turn spend a round the user already stopped.
            machine.pause(self._pause_reason)
            return
        self._round_started_at = time.monotonic()
        self._round_goal_progress = False
        self._round_worker_stall = None
        # Deliver any pending background notifications that finished while paused
        # before sending the round prompt so the model has full context.
        bg = getattr(self._worker, "background", None)
        while not recovering and bg is not None and bg.has_pending_deliveries:
            if self._cancel_event.is_set():
                machine.pause(self._pause_reason)
                return
            if machine.remaining_seconds() <= 0:
                machine.pause(STOP_MAX_DURATION)
                return
            notif = bg.pop_next_delivery()
            if notif is None:
                break
            notif_text = format_background_notification(notif)
            async for event in self._run_one_worker_turn(
                notif_text, initial_notifications=(notif,)
            ):
                yield event
            if not self._last_worker_ok:
                return
        async for event in self._run_one_worker_turn(prompt):
            yield event
        if not self._last_worker_ok:
            return
        async for event in self._drain_worker_background():
            yield event

    async def _verify_phase(self, round_no: int) -> AsyncIterator[GoalEvent]:
        """Checks then (conditionally) the reviewer; records the round."""
        machine = self._machine
        outcomes: list[CheckOutcome] = []
        if machine.criteria.checks:
            bash = BashTool(self._root)
            total = len(machine.criteria.checks)
            for index, command in enumerate(machine.criteria.checks, 1):
                if self._cancel_event.is_set():
                    machine.pause(self._pause_reason)
                    return
                remaining = machine.remaining_seconds()
                if remaining <= 0:
                    machine.pause(STOP_MAX_DURATION)
                    return
                timeout = int(max(1, min(machine.budget.check_timeout_seconds, remaining)))
                yield GoalCheckStarted(round_no, index, total, command)
                self._active_cancel = bash.interrupt
                try:
                    outcome = await run_goal_check(
                        bash=bash,
                        command=command,
                        timeout=timeout,
                        cancel_event=self._cancel_event,
                    )
                finally:
                    self._active_cancel = None
                if outcome is None:
                    machine.pause(self._pause_reason)
                    return
                outcomes.append(outcome)
                yield GoalCheckFinished(round_no, index, total, outcome)
        verdict: ReviewVerdict | None = None
        all_passed = all(item.passed for item in outcomes)
        if machine.criteria.reviewer and all_passed:
            async for event in self._reviewer_phase(round_no, tuple(outcomes)):
                yield event
            verdict = self._reviewer_verdict
            if verdict is None:
                return  # interrupted or failed; the machine is already paused
        preview, files = machine.take_staged_result()
        after = await asyncio.to_thread(git_change_hint_sync, self._root)
        git_changed = self._git_before is not None and after != self._git_before
        # Steering that arrived during the round is not absorbed yet: passing
        # every criterion must not end the goal over an unread instruction.
        achieved = (
            all_passed
            and (verdict is None or verdict.verdict == "achieved")
            and not machine.pending_steering
        )
        record = GoalRoundRecord(
            round_no=round_no,
            worker_reply_preview=preview,
            files=files,
            checks=tuple(outcomes),
            review=verdict,
            failure_fingerprint=compute_failure_fingerprint(tuple(outcomes), verdict),
            stalled=False,
            duration_ms=self._round_duration_ms(),
            steering_applied=machine.applied_steering,
            goal_progress=self._round_goal_progress,
            worker_stall_reason=self._round_worker_stall,
        )
        self._round_goal_progress = False
        self._round_worker_stall = None
        previous = machine.rounds[-1] if machine.rounds else None
        if not achieved:
            record = replace(
                record,
                stalled=is_round_stalled(record, previous, git_changed=git_changed),
            )
        machine.finish_round(record)
        if verdict is not None and verdict.verdict == "blocked":
            machine.pause(STOP_REVIEWER_BLOCKED)
            return
        if (
            verdict is not None
            and verdict.parse_fallback
            and previous is not None
            and previous.review is not None
            and previous.review.parse_fallback
        ):
            machine.pause(STOP_REVIEWER_FAILED)
            return
        if achieved:
            machine.achieve()

    async def _reviewer_phase(
        self, round_no: int, outcomes: tuple[CheckOutcome, ...]
    ) -> AsyncIterator[GoalEvent]:
        """One isolated reviewer round; sets ``_reviewer_verdict`` or pauses."""
        machine = self._machine
        self._reviewer_verdict = None
        if self._reviewer_factory is None:
            machine.pause(STOP_REVIEWER_FAILED)
            self.last_error = SnowError(
                "invalid_arguments",
                "The goal enables the reviewer but no reviewer session factory"
                " was provided.",
            )
            return
        machine.begin_verify("reviewer")
        if machine.remaining_seconds() <= 0:
            machine.pause(STOP_MAX_DURATION)
            return
        try:
            session, api_key = self._reviewer_factory()
        except SnowError as err:
            machine.pause(STOP_REVIEWER_FAILED)
            self.last_error = err
            return
        prompt = build_reviewer_prompt(
            objective=machine.objective,
            steering_history=machine.steering_history,
            round_no=round_no,
            files_this_round=machine.staged_files,
            total_files=tuple(machine.total_files),
            worker_reply_preview=machine.staged_reply_preview,
            checks=outcomes,
            worker_stall_reason=self._round_worker_stall,
        )
        entry = getattr(session, "entry", None)
        yield GoalReviewStarted(round_no, str(getattr(entry, "id", "?")))
        if self._cancel_event.is_set():
            # Requested after the last check and before this turn started,
            # when no step was active: stop here; /goal resume re-runs the
            # verification of the finished worker round.
            machine.pause(self._pause_reason)
            return
        self._active_cancel = getattr(session, "cancel", None)
        try:
            verdict = await run_goal_review(
                session=session, api_key=api_key, prompt=prompt, observe=self._observe_model_wait
            )
        except _GoalInterrupted:
            machine.pause(self._pause_reason)
            return
        except _ReviewerTurnFailed as failure:
            machine.pause(STOP_REVIEWER_FAILED)
            self.last_error = SnowError(
                failure.code, failure.message, next_steps=failure.next_steps
            )
            return
        finally:
            self._active_cancel = None
        self._reviewer_verdict = verdict
        yield GoalReviewFinished(round_no, verdict)
