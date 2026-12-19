"""The Goal-loop blocks: the start, round and terminal dividers and the live
check and reviewer rows. Every block is append-only like the rest of the
transcript; failures and pauses stay visible in every view."""

from __future__ import annotations

from typing import Any

from ...core.agent_goal import CheckOutcome, GoalSnapshot, ReviewVerdict
from .tool_render import clip_utf8 as _clip_utf8
from .tool_render import (
    render_goal_check_cancelled,
    render_goal_check_finished,
    render_goal_check_running,
    render_goal_review_cancelled,
    render_goal_review_running,
    render_goal_review_verdict,
)
from .transcript_blocks import _BlockEmitter


class _GoalBlocks(_BlockEmitter):
    """Goal-loop dividers and the live check / review rows."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The Goal check / review row currently shown live on the page.
        self._active_goal_check: tuple[str, int, int, str, bool] | None = None
        self._active_goal_review: tuple[str, bool] | None = None

    def goal_started(self, snapshot: GoalSnapshot) -> None:
        """The ``goal started`` divider plus a one-line objective preview."""
        criteria = snapshot.criteria
        checks = len(criteria.checks)
        noun = "check" if checks == 1 else "checks"
        tail = " + reviewer" if criteria.reviewer else " (no reviewer)"
        self.divider(
            f"goal started · max {snapshot.budget.max_rounds} rounds · {checks} {noun}{tail}"
        )
        first = snapshot.objective.splitlines()[0] if snapshot.objective else ""
        self._block("note", [(row, "note") for row in self._hang(_clip_utf8(first, 200), 2)])

    def goal_check_started(
        self, round_no: int, index: int, total: int, command: str
    ) -> None:
        """Show an in-progress Goal check row on the live page."""
        if self.final_only or not self.visual_thinking or self.on_tool_event is None:
            return
        key = f"goal-check-{round_no}-{index}"
        lead_blank = bool(
            self._emitted and not self._at_blank and self._last_kind != "tool"
        )
        rows = render_goal_check_running(
            index, total, command, width=self.row_width, style_for=self._style
        )
        chunk = self._compose_with_lead(rows, lead_blank=lead_blank)
        if not chunk:
            return
        self._active_goal_check = (key, index, total, command, lead_blank)
        self._mark_written(chunk)
        self._last_kind = "tool"
        self.on_tool_event("start", key, chunk, chunk)

    def goal_check_result(self, index: int, total: int, outcome: CheckOutcome) -> None:
        """One check row; failures always print, successes honor final-only."""
        active = self._active_goal_check
        self._active_goal_check = None
        if outcome.passed and self.final_only:
            return
        closed_rows, opened_rows = render_goal_check_finished(
            index, total, outcome, width=self.row_width, style_for=self._style
        )
        live = active is not None and active[1] == index and active[2] == total
        key = active[0] if live else f"goal-check-{index}"
        lead_blank = active[4] if live else False
        self._emit_tool_pair(
            call_id=key,
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=live,
            lead_blank=lead_blank,
        )

    def goal_review_started(self, round_no: int, model_id: str) -> None:
        """Show an in-progress Goal reviewer row on the live page."""
        del model_id
        if self.final_only or not self.visual_thinking or self.on_tool_event is None:
            return
        key = f"goal-review-{round_no}"
        lead_blank = bool(
            self._emitted and not self._at_blank and self._last_kind != "review"
        )
        rows = render_goal_review_running(style_for=self._style)
        chunk = self._compose_with_lead(rows, lead_blank=lead_blank)
        if not chunk:
            return
        self._active_goal_review = (key, lead_blank)
        self._mark_written(chunk)
        self._last_kind = "review"
        self.on_tool_event("start", key, chunk, chunk)

    def goal_review_verdict(self, round_no: int, verdict: ReviewVerdict) -> None:
        """The compact review verdict; printed in every output mode."""
        active = self._active_goal_review
        self._active_goal_review = None
        closed_rows, opened_rows = render_goal_review_verdict(
            verdict, style_for=self._style
        )
        live = active is not None
        key = active[0] if live else f"goal-review-{round_no}"
        lead_blank = active[1] if live else False
        self._emit_tool_pair(
            call_id=key,
            kind="review",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=live,
            lead_blank=lead_blank,
        )

    def goal_terminal(self, snapshot: GoalSnapshot) -> None:
        """The final divider and the next-step summary; failures stay visible."""
        self._abandon_goal_live()
        status = snapshot.status
        seconds = snapshot.active_elapsed_seconds
        self.divider(
            f"goal {status} · {snapshot.completed_rounds}/{snapshot.budget.max_rounds}"
            f" rounds · {seconds:.0f}s active"
        )
        reason = snapshot.stop_reason
        if status == "achieved":
            row, key = "Goal achieved · All criteria passed", "success"
        elif status == "paused":
            hints = {
                "max_rounds_reached": "extend with /goal resume --max-rounds N",
                "max_duration_reached": "extend with /goal resume --max-duration DUR",
                "max_stalls_reached": "intervene, then /goal resume [note]",
                "reviewer_blocked": "resolve the reviewer's blockers, then /goal resume",
                "steering_pending_at_budget": "extend with /goal resume --max-rounds N",
                "turn_failed": "check the error above, then /goal resume",
                "user_interrupted": "/goal resume continues from here",
                "user_paused": "/goal resume continues from here",
            }
            row = (
                f"goal paused ({reason}); {hints.get(reason, '/goal resume continues')}."
            )
            key = "warning"
        else:
            row = f"goal failed ({reason}); /goal clear removes it."
            key = "error"
        self._block(key, [(row_, key) for row_ in self._hang(row, 2)])

    def _abandon_goal_live(self) -> None:
        """Converge any interrupted in-flight Goal check or review row on the page."""
        check = self._active_goal_check
        self._active_goal_check = None
        if check is not None:
            key, index, total, command, lead_blank = check
            rows = render_goal_check_cancelled(
                index, total, command, width=self.row_width, style_for=self._style
            )
            self._emit_tool_pair(
                call_id=key,
                kind="tool",
                closed_rows=rows,
                opened_rows=rows,
                live=True,
                lead_blank=lead_blank,
            )
        review = self._active_goal_review
        self._active_goal_review = None
        if review is not None:
            key, lead_blank = review
            rows = render_goal_review_cancelled(style_for=self._style)
            self._emit_tool_pair(
                call_id=key,
                kind="review",
                closed_rows=rows,
                opened_rows=rows,
                live=True,
                lead_blank=lead_blank,
            )
