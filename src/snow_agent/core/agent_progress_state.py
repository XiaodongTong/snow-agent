"""Local progress diagnostics. All references use zero-based session message indices."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields

STALL_REASONS = {
    "repeated_failure": "repeated tool failures without progress",
    "tool_failures": "consecutive failing batches without progress",
    "empty_search": "consecutive empty searches without progress",
    "no_progress": "consecutive batches without new evidence, changes or checks",
    "off_goal_exploration": "consecutive batches expanding outside the user's goal",
    "insufficient_evidence": "repeated candidate answers missing key evidence for the user's goal",
    "sparse_progress": "progress in at most a quarter of recent tool batches",
    "costly_exploration": "sustained high token use across many evidence sources",
    "rising_exploration_cost": "exploration token use rose another 50% or more after warning",
    "recovery_exhausted": "autonomous self-correction and replanning limit exhausted without resolving the goal",
    "blocked_no_direction": "insufficient evidence to conclude and no viable alternative direction remains",
}


@dataclass(frozen=True)
class BlockedReport:
    """Structured explanation emitted when autonomous exploration stops without completion."""

    reason: str
    blocking_reason: str
    confirmed_facts: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    abandoned_directions: tuple[str, ...] = ()

    def format_text(self) -> str:
        lines = [
            f"Blocked (not a completed conclusion): {self.blocking_reason}",
            "Confirmed facts:",
            *(f"- {item}" for item in (self.confirmed_facts or ("None confirmed yet.",))),
            "Unresolved questions:",
            *(f"- {item}" for item in (self.open_questions or ("Goal requirements remain unverified.",))),
        ]
        if self.abandoned_directions:
            lines.append("Attempted directions that did not resolve the goal:")
            lines.extend(f"- {item}" for item in self.abandoned_directions)
        return "\n".join(lines)

    def public(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "blocking_reason": self.blocking_reason,
            "confirmed_facts": list(self.confirmed_facts),
            "open_questions": list(self.open_questions),
            "abandoned_directions": list(self.abandoned_directions),
        }

ACCEPTANCE_STATES = ("unknown", "insufficient", "ready", "satisfied")
GOAL_RELATIONS = ("advancing", "hypothesis_eliminated", "unrelated", "no_new_info")
GOAL_GUIDANCE_PREFIX = "[Snow Goal Assessment]"

_OPTIONAL_FIELDS = frozenset({"acceptance", "goal_relation", "off_goal_evidence", "goal_insights"})


@dataclass(frozen=True)
class ProgressSnapshot:
    scope: int
    batch: int = 0
    last_advance: int | None = None
    last_change: int | None = None
    answer: int | None = None
    delivery_for: int | None = None
    # Deltas at this boundary, in model call order.
    deliveries: tuple[int, ...] = ()
    new_evidence: tuple[int, ...] = ()
    off_goal_evidence: tuple[int, ...] = ()
    repeated: tuple[int, ...] = ()
    repeat_sources: tuple[int, ...] = ()
    empty_searches: tuple[int, ...] = ()
    failures: tuple[int, ...] = ()
    repeated_failures: tuple[int, ...] = ()
    changes: tuple[int, ...] = ()
    unchanged: tuple[int, ...] = ()
    checks_passed: tuple[int, ...] = ()
    checks_failed: tuple[int, ...] = ()
    # Outstanding work and current check results survive intervening batches.
    pending_tools: tuple[int, ...] = ()
    closed_tools: tuple[int, ...] = ()
    checks_due: tuple[int, ...] = ()
    current_passes: tuple[int, ...] = ()
    stall_reason: str | None = None
    acceptance: str = "unknown"
    goal_relation: str | None = None
    goal_insights: int = 0

    @property
    def advance_refs(self) -> set[int]:
        checks = set(self.checks_passed).intersection(self.current_passes)
        evidence = set(self.new_evidence).difference(self.off_goal_evidence)
        return checks.difference(self.repeated).union(evidence, self.changes)

    @property
    def advanced(self) -> bool:
        if self.goal_relation == "unrelated":
            checks = set(self.checks_passed).intersection(self.current_passes)
            return bool(checks.difference(self.repeated) or self.changes)
        if self.goal_relation == "hypothesis_eliminated":
            return True
        return bool(self.advance_refs)

    @property
    def remaining(self) -> tuple[str, ...]:
        """Observable work conditions plus goal-evidence readiness."""
        reasons = []
        if self.answer is None:
            reasons.append("answer")
        if self.acceptance == "insufficient":
            reasons.append("evidence")
        if self.pending_tools:
            reasons.append("tool_results")
        if self.checks_due:
            reasons.append("recheck")
        if self.last_change is not None and not self.current_passes:
            reasons.append("verify_changes")
        return tuple(reasons)

    @property
    def can_finish(self) -> bool:
        """Whether the turn has a verified-ready answer and no outstanding conditions."""
        return not self.remaining

    def public(self) -> dict:
        return dict(
            asdict(self), advanced=self.advanced, remaining=self.remaining,
            can_finish=self.can_finish,
        )

    @classmethod
    def decode(cls, data: object) -> ProgressSnapshot | None:
        """Discard invalid optional metadata. Never echo untrusted fields."""
        if not isinstance(data, dict) or "scope" not in data:
            return None
        values = {}
        for field in fields(cls):
            present = field.name in data
            value = data.get(field.name)
            if not present and field.name in _OPTIONAL_FIELDS:
                continue
            if field.name == "stall_reason":
                if isinstance(value, str) and value in STALL_REASONS:
                    values[field.name] = value
            elif field.name == "acceptance":
                if not isinstance(value, str) or value not in ACCEPTANCE_STATES:
                    return None
                values[field.name] = value
            elif field.name == "goal_relation":
                if value is None:
                    continue
                if not isinstance(value, str) or value not in GOAL_RELATIONS:
                    return None
                values[field.name] = value
            elif field.default == ():
                if not isinstance(value, list) or any(type(i) is not int or i < 0 for i in value):
                    return None
                values[field.name] = tuple(value)
            elif value is None and field.default is None:
                continue
            elif type(value) is int and value >= 0:
                values[field.name] = value
            else:
                return None
        return cls(**values)
