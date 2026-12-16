"""Bounded autonomous self-correction directives and blocked explanations.

Pure helpers used by :mod:`~snow_agent.core.agent_goal_assess` when
exploration stalls or drifts outside the user's goal. Keeps directive
formatting, active-recovery tracking and structured blocked reports
separate from model-call orchestration and the turn loop.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .agent_progress_state import GOAL_GUIDANCE_PREFIX, STALL_REASONS, BlockedReport, ProgressSnapshot

RECOVERY_ACTIONS = (
    "continue",
    "deliver",
    "narrow",
    "replan",
    "wait_background",
    "blocked",
)

#: Hard per-scope caps so self-correction and replanning can never loop forever.
MAX_RECOVERIES = 3
MAX_REPLANS = 2
MAX_UNFOLLOWED_NARROW = 2


@dataclass(frozen=True)
class ActiveRecovery:
    """The strategy change currently expected on the next tool batch."""

    action: str  # "narrow" | "replan"
    trigger: str
    batch: int
    target: str = ""
    unfollowed: int = 0

    def public(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "trigger": self.trigger,
            "batch": self.batch,
            "target": self.target,
            "unfollowed": self.unfollowed,
        }


def format_recovery_deliver(focus: str, *, findings: Sequence[str] = ()) -> str:
    """Directive forcing conclusion delivery strictly from verified observed evidence."""
    lines = [
        f"{GOAL_GUIDANCE_PREFIX} Verified evidence is sufficient to answer the user's goal.",
        "Stop calling tools and deliver the conclusion now. Base every claim strictly"
        " on the observed evidence in this conversation; do not expand search scope or"
        " invent unverified details.",
    ]
    if findings:
        lines.append("Confirmed evidence to include:")
        lines.extend(f"- {item}" for item in findings[:6])
    if focus:
        lines.append(f"Focus: {focus}")
    return "\n".join(lines)


def format_recovery_narrow(
    missing_evidence: Sequence[str],
    focus: str,
    *,
    attempt: int,
    limit: int,
    trigger: str | None = None,
) -> str:
    """Directive narrowing investigation strictly to the remaining key evidence gap."""
    header = f"{GOAL_GUIDANCE_PREFIX} [Recovery {attempt}/{limit}: narrow]"
    if trigger:
        header += f" Triggered by {trigger}."
    lines = [
        header,
        "Stop expanding into unrelated modules or repeating prior searches.",
        "Verify ONLY the specific missing key evidence below; once verified, deliver"
        " the conclusion. If the gap cannot be verified, state what is missing instead"
        " of claiming completion:",
    ]
    for item in missing_evidence[:5]:
        lines.append(f"- {item}")
    if focus:
        lines.append(f"Next step: {focus}")
    return "\n".join(lines)


def format_recovery_replan(
    *,
    next_hypothesis: str,
    focus: str,
    missing_evidence: Sequence[str],
    abandoned_directions: Sequence[str],
    attempt: int,
    limit: int,
    trigger: str | None = None,
) -> str:
    """Directive abandoning an ineffective direction and switching to a new hypothesis."""
    header = f"{GOAL_GUIDANCE_PREFIX} [Recovery replan {attempt}/{limit}]"
    if trigger:
        header += f" Triggered by {trigger}."
    lines = [
        header,
        "The previous investigation direction did not advance the user's goal."
        " Change strategy now and do NOT repeat the ineffective direction(s):",
    ]
    for item in abandoned_directions[-4:]:
        lines.append(f"- Abandoned: {item}")
    if next_hypothesis:
        lines.append(f"New hypothesis / plan: {next_hypothesis}")
    if missing_evidence:
        lines.append("Key evidence to verify under the new hypothesis:")
        lines.extend(f"- {item}" for item in missing_evidence[:5])
    if focus:
        lines.append(f"Next step: {focus}")
    return "\n".join(lines)


def build_blocked_report(
    reason: str,
    *,
    blocking_reason: str = "",
    findings: Sequence[str] = (),
    eliminated: Sequence[str] = (),
    missing: Sequence[str] = (),
    abandoned: Sequence[str] = (),
    files: Sequence[Any] = (),
    step: ProgressSnapshot | None = None,
) -> BlockedReport:
    """Build a factual blocked explanation (confirmed facts, open questions, reason)."""
    confirmed: list[str] = []
    for item in findings:
        if item not in confirmed:
            confirmed.append(item)
    for item in eliminated:
        entry = f"Ruled out: {item}"
        if entry not in confirmed:
            confirmed.append(entry)
    for item in files:
        path = item["path"] if isinstance(item, dict) else getattr(item, "path", None)
        change = item["change"] if isinstance(item, dict) else getattr(item, "change", None)
        if path and change:
            entry = f"Workspace change kept: {path} ({change})"
            if entry not in confirmed:
                confirmed.append(entry)
    if step is not None and step.current_passes:
        confirmed.append(f"Passing checks observed at messages {list(step.current_passes)}.")

    unresolved: list[str] = []
    for item in missing:
        if item not in unresolved:
            unresolved.append(item)
    if not unresolved and step is not None and step.remaining:
        labels = {
            "answer": "No verified final conclusion produced yet.",
            "evidence": "Key verifiable evidence for the user's goal is still missing.",
            "tool_results": "Pending tool or background results have not been incorporated.",
            "recheck": "Checks invalidated by changes still need to be re-run.",
            "verify_changes": "Workspace changes have not yet been verified by a passing check.",
        }
        for key in step.remaining:
            text = labels.get(key, f"Unmet condition: {key}.")
            if text not in unresolved:
                unresolved.append(text)

    default_reason = STALL_REASONS.get(reason, reason)
    detail = blocking_reason.strip()
    if detail and default_reason.lower() not in detail.lower():
        final_reason = f"{detail} ({default_reason})"
    else:
        final_reason = detail or default_reason
    return BlockedReport(
        reason=reason,
        blocking_reason=final_reason,
        confirmed_facts=tuple(confirmed[:10]),
        open_questions=tuple(unresolved[:8]),
        abandoned_directions=tuple(abandoned[:6]),
    )
