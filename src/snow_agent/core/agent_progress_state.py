"""Local progress diagnostics. All references use zero-based session message indices."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields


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

    @property
    def advance_refs(self) -> set[int]:
        checks = set(self.checks_passed).intersection(self.current_passes)
        return checks.difference(self.repeated).union(self.new_evidence, self.changes)

    @property
    def advanced(self) -> bool:
        return bool(self.advance_refs)

    @property
    def remaining(self) -> tuple[str, ...]:
        """Observable conditions only. No inference about natural-language intent."""
        reasons = []
        if self.answer is None:
            reasons.append("answer")
        if self.pending_tools:
            reasons.append("tool_results")
        if self.checks_due:
            reasons.append("recheck")
        if self.last_change is not None and not self.current_passes:
            reasons.append("verify_changes")
        return tuple(reasons)

    @property
    def can_finish(self) -> bool:
        """Advisory readiness under known conditions, independent of loop control."""
        return not self.remaining

    def public(self) -> dict:
        return dict(
            asdict(self), advanced=self.advanced, remaining=self.remaining,
            can_finish=self.can_finish, acceptance="unknown",
        )

    @classmethod
    def decode(cls, data: object) -> ProgressSnapshot | None:
        """Discard invalid optional metadata. Never echo untrusted fields."""
        if not isinstance(data, dict) or "scope" not in data:
            return None
        values = {}
        for field in fields(cls):
            value = data.get(field.name)
            if field.default == ():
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
