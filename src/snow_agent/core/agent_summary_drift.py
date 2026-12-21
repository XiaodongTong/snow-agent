"""Compare a proposed checkpoint with the original evidence of changed facts."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from .agent_evidence import Evidence

REFERENCE = re.compile(r"\[msg:([^\]\n]*)\]", re.I)
_EXIT = re.compile(
    r"(?:\bexit(?:[ _-]?(?:code|status))?|退出(?:码|状态)?(?:为)?)\s*[:=：]?\s*(-?\d+)",
    re.I,
)
_NO_SUCCESS = re.compile(
    r"\b(?:not evidenced by (?:a )?|no |not )successful\b", re.I
)
_PASSED = re.compile(
    r"\b(?:tests?|checks?|build|lint|validation|verification)\b.{0,24}"
    r"\b(?:passed|succeeded|green|successful)\b"
    r"|(?:测试|验收|检查|验证|构建).{0,4}(?<!未)(?<!没)(?:通过|成功)",
    re.I,
)
_FAILED = re.compile(
    r"\b(?:tests?|checks?|build|lint|validation|verification)\b.{0,24}\b(?:failed|failure)\b"
    r"|(?:测试|验收|检查|验证|构建).{0,4}(?:失败|未通过|没通过)",
    re.I,
)
_PENDING = re.compile(
    r"\b(?:not yet|unverified|pending|still need|awaiting|to run|not run|not passed|"
    r"never passed|unchecked|must run)\b"
    r"|尚[待未]|未(?:验证|运行|测试|验收|检查)|待(?:验证|运行|测试|验收|检查)",
    re.I,
)
_TIMEOUT = re.compile(
    r"\btimed out\b(?:\s*[:=：]\s*(no|false)\b)?|\bdeadline exceeded\b|(?:命令|测试|检查|构建)超时",
    re.I,
)
_SIGNAL = re.compile(r"\bsignal\s+(\d+)\b|信号\s*(\d+)", re.I)
_CHECK = re.compile(r"\b(?:tests?|pytest|checks?|build|lint|ruff|verify|validate|unittest)\b", re.I)


def sources(text: str) -> set[int]:
    return {
        int(value)
        for value in REFERENCE.findall(text)
        if re.fullmatch(r"0|[1-9][0-9]{0,15}", value)
    }


def claim(text: str) -> str:
    return " ".join(REFERENCE.sub("", text).split())


@dataclass(frozen=True)
class Record:
    index: int
    role: str
    evidence: Evidence
    user_instruction: bool = False

    def wire(self) -> list:
        item = self.evidence
        text = item.text
        if self.role == "tool":
            text = f"{', '.join(item.tools)}: {text}"
            for status in item.bash:
                text += (
                    f"\n[Stored Bash status: exit code {status.exit_code}, "
                    f"timed out: {'yes' if status.timed_out else 'no'}]"
                )
        return [self.index, self.role, text]


@dataclass
class Assessment:
    fields: dict[str, str]
    disputed: dict[str, set[int]]
    corrected: bool = False

    def restore(self, field: str, value: str) -> None:
        self.fields[field] = value
        self.disputed.pop(field, None)
        self.corrected = True


class DriftError(ValueError):
    """A contradiction or unsupported change makes this fold unsafe."""


def _lines(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.strip()}


def _states(line: str, record: Callable[[int], Record | None]):
    for index in sources(line):
        item = record(index)
        if item is not None:
            yield from item.evidence.bash


def _check_execution(line: str, record: Callable[[int], Record | None]) -> bool:
    """Return False for missing citations, reject contradictory evidence outright."""
    supported = True
    # A citation is evidence for its own clause. This keeps a later success
    # elsewhere in the field from overriding an older failure's exit code.
    for clause in re.split(r"[;；。]", line):
        text = claim(clause)
        exits = [int(value) for value in _EXIT.findall(text)]
        signals = [int(a or b) for a, b in _SIGNAL.findall(text)]
        passed = _PASSED.search(_NO_SUCCESS.sub("", text))
        failed = _FAILED.search(text)
        # Record.wire includes "timed out: no" even for normal exits.
        timeouts = {match[1] is None for match in _TIMEOUT.finditer(text)}
        if _PENDING.search(text):
            passed, failed = None, None
            timeouts.clear()
        if not (exits or signals or passed or failed or timeouts):
            continue
        states = list(_states(clause, record))
        if not states:
            supported = False
            continue
        if any(
            (exits and any(code != status.exit_code for code in exits))
            or (signals and any(signal != -status.exit_code for signal in signals))
            or (passed and (status.exit_code != 0 or status.timed_out))
            or (failed and status.exit_code == 0 and not status.timed_out)
            or (timeouts and timeouts != {status.timed_out})
            or ((passed or failed) and not _CHECK.search(status.invocation[0]))
            for status in states
        ):
            raise DriftError("Original execution status does not support the summary.")
    return supported


def assess(
    before: dict[str, str],
    after: dict[str, str],
    support: dict[str, set[int]],
    first: int,
    record: Callable[[int], Record | None],
    observed: list[Record],
    *,
    review: bool = False,
) -> Assessment:
    result = Assessment(after.copy(), {})
    authorities = {item.index for item in observed if item.user_instruction}
    for field, value in after.items():
        old = before.get(field, "")
        if value == old:
            continue
        old_lines, new_lines = _lines(old), _lines(value)
        removed, added = old_lines - new_lines, new_lines - old_lines
        cited = sources(value)
        fresh_citations = {i for i in cited if i >= first}
        fresh = fresh_citations | support.get(field, set())
        evidence = [item for i in sorted(fresh) if (item := record(i)) is not None]
        authority = {item.index for item in evidence if item.user_instruction}

        # An old source may travel with its original claim. Linking it to a
        # different statement needs new evidence for that statement as well.
        for line in added:
            refs = sources(line)
            same_claim = any(claim(line) == claim(previous) for previous in old_lines)
            if refs and max(refs) < first and not same_claim:
                raise DriftError("An old citation was used for a new claim.")
            missing_execution = not _check_execution(line, record)
            missing_completion = field == "completed_and_evidence" and not any(
                item.role == "tool" or item.user_instruction
                for i in refs
                if (item := record(i)) is not None
            )
            if missing_execution or missing_completion:
                # Only review sources proposed for this field or the actual
                # results of cited calls. Never infer success from narration.
                candidates = {
                    item.index
                    for item in observed
                    if (item.index in fresh or item.evidence.call_index in refs)
                    and (item.role == "tool" or item.user_instruction)
                    and (not missing_execution or item.evidence.bash)
                }
                if review or not candidates:
                    if missing_execution:
                        raise DriftError("Execution claim lacks a cited Bash result.")
                    raise DriftError("Reported completion has no original tool or user evidence.")
                result.disputed.setdefault(field, set()).update(cited | candidates)

        if field == "objective_and_constraints" and not authority:
            if old or first or cited or not authorities:
                result.restore(field, old)
                continue
        missing_source = any(
            sources(previous)
            and any(claim(line) == claim(previous) and not sources(line) for line in added)
            for previous in removed
        )
        if missing_source and not fresh_citations:
            result.restore(field, old)
            continue
        if not removed:
            continue
        if not fresh:
            result.restore(field, old)
            continue

        if field in {"unverified", "remaining", "next_steps"}:
            has_verified = any(
                state.exit_code == 0 and not state.timed_out
                for item in evidence
                for state in item.evidence.bash
            )
            if field == "unverified" and not (has_verified or authority):
                result.restore(field, old)
                continue
            if not authority and not any(item.evidence.successful_tool for item in evidence):
                result.restore(field, old)
                continue

        old_status = [
            state for line in removed for state in _states(line, record) if state.invocation[0]
        ]
        new_status = [state for item in evidence for state in item.evidence.bash]
        if (
            old_status
            and new_status
            and not authority
            and any(
                not any(state.invocation == previous.invocation for state in new_status)
                for previous in old_status
            )
        ):
            raise DriftError("A different command cannot replace the cited execution result.")
        # Replacing or removing an existing item remains a semantic judgment
        # even when its new evidence is well formed.
        if not review:
            result.disputed.setdefault(field, set()).update(
                fresh,
                *(sources(line) for line in removed | added),
            )
            if field == "objective_and_constraints":
                result.disputed[field].update(authorities)
    return result


def check_latest_execution(
    before: dict[str, str],
    after: dict[str, str],
    record: Callable[[int], Record | None],
    observed: list[Record],
) -> None:
    # A no-op delta cannot hide a changed outcome for the same known command.
    # Keep the older result as historical evidence when the new one is also cited.
    latest = {
        status.invocation: (item.index, status)
        for item in observed
        for status in item.evidence.bash
        if status.invocation[0]
    }
    if not latest:
        return
    cited = set().union(
        *(
            sources(after[key])
            for key in (
                "completed_and_evidence",
                "failed_attempts",
                "unverified",
                "remaining",
                "next_steps",
            )
        )
    )
    for field in ("completed_and_evidence", "unverified"):
        for old in _states(f"{before[field]}\n{after[field]}", record):
            current = latest.get(old.invocation)
            if current is None:
                continue
            index, status = current
            if index not in cited and (status.exit_code, status.timed_out) != (
                old.exit_code,
                old.timed_out,
            ):
                raise DriftError("Summary omitted a newer outcome for a cited command.")
