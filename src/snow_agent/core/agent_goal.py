"""Goal loop domain model: criteria, budgets, state machine and prompts.

A goal turns the single-turn agent loop into a bounded iterate-until-accepted
cycle: one worker round, then deterministic checks and (unless disabled) an
independent read-only reviewer decide whether to continue, and their
structured findings become the next round's feedback. This module owns the
pure domain layer - frozen snapshots and events, spec/budget validation,
stall fingerprints, reviewer verdict parsing and the round prompts - with no
I/O, no asyncio and no Textual, so the interactive chat and ``agent run
--goal`` drive the exact same state machine. Orchestration (processes,
sessions) lives in :mod:`~snow_agent.core.agent_goal_verify`; logging here
records metadata and enumerations only, never the objective, steering,
commands or output text.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

from .agent_shell import MAX_BASH_COMMAND_CHARS
from .agent_tools import FileChange
from .errors import SnowError

#: Goal lifecycle states (idle only exists as "no goal object" upstream).
GoalStatus = Literal["working", "verifying", "paused", "achieved", "failed"]
#: Sub-phase of ``verifying``: deterministic checks, then the reviewer.
VerifyPhase = Literal["checks", "reviewer"]
#: The reviewer's structured verdict kinds.
ReviewVerdictKind = Literal["achieved", "continue", "blocked"]

#: Terminal / pausing stop reasons (``achieved`` is the success one).
STOP_ACHIEVED = "achieved"
STOP_USER_INTERRUPTED = "user_interrupted"
STOP_USER_PAUSED = "user_paused"
STOP_MAX_ROUNDS = "max_rounds_reached"
STOP_MAX_STALLS = "max_stalls_reached"
STOP_MAX_DURATION = "max_duration_reached"
STOP_STEERING_AT_BUDGET = "steering_pending_at_budget"
STOP_REVIEWER_BLOCKED = "reviewer_blocked"
STOP_TURN_FAILED = "turn_failed"
STOP_REVIEWER_FAILED = "reviewer_failed"

#: Hard caps for one goal's spec (mirrors the CLI option ranges).
MAX_GOAL_CHECKS = 10
MAX_ROUNDS_LIMIT = 50
MAX_STALLS_LIMIT = 10
MIN_DURATION_SECONDS = 10.0
MAX_DURATION_SECONDS = 43200.0  # 12h
MIN_CHECK_TIMEOUT = 1
MAX_CHECK_TIMEOUT = 600

#: Output excerpt budget per stream of one check outcome (UTF-8 bytes).
CHECK_EXCERPT_BYTES = 4096
#: Worker reply preview carried into the reviewer prompt (UTF-8 bytes).
REPLY_PREVIEW_BYTES = 2048
#: GoalRoundRecord preview budget (UTF-8 bytes).
ROUND_PREVIEW_BYTES = 1024
#: Review verdict list caps.
MAX_VERDICT_ITEMS = 20
MAX_VERDICT_ITEM_CHARS = 500

DEFAULT_MAX_ROUNDS = 8
DEFAULT_MAX_STALLS = 2
DEFAULT_MAX_DURATION_SECONDS = 1800.0
DEFAULT_CHECK_TIMEOUT_SECONDS = 120

_GOAL_ID_PREFIX = "g-"


@dataclass(frozen=True)
class GoalCriteria:
    """What accepts the goal: deterministic checks plus an optional reviewer."""

    checks: tuple[str, ...] = ()
    reviewer: bool = True
    reviewer_model_id: str | None = None


@dataclass(frozen=True)
class GoalBudget:
    """Hard budgets that stop the loop instead of letting it spin."""

    max_rounds: int = DEFAULT_MAX_ROUNDS
    max_stalls: int = DEFAULT_MAX_STALLS
    max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS
    check_timeout_seconds: int = DEFAULT_CHECK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class CheckOutcome:
    """One deterministic check command's bounded result."""

    command: str
    exit_code: int | None
    timed_out: bool
    passed: bool  # exit_code == 0 and not timed_out
    duration_ms: int
    stdout_excerpt: str
    stderr_excerpt: str
    truncated: bool


@dataclass(frozen=True)
class ReviewVerdict:
    """The independent reviewer's structured verdict."""

    verdict: ReviewVerdictKind
    summary: str
    gaps: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    parse_fallback: bool = False


@dataclass(frozen=True)
class GoalRoundRecord:
    """One completed worker round with its verification outcome."""

    round_no: int
    worker_reply_preview: str
    files: tuple[FileChange, ...]
    checks: tuple[CheckOutcome, ...]
    review: ReviewVerdict | None
    failure_fingerprint: str | None  # None once the round passed
    stalled: bool
    duration_ms: int
    steering_applied: tuple[str, ...]
    goal_progress: bool = False
    worker_stall_reason: str | None = None

    @property
    def passed_checks(self) -> int:
        return sum(1 for check in self.checks if check.passed)


@dataclass(frozen=True)
class GoalSnapshot:
    """Immutable view of the goal state for UIs and JSON output."""

    goal_id: str
    objective: str
    criteria: GoalCriteria
    budget: GoalBudget
    status: GoalStatus
    verify_phase: VerifyPhase | None
    current_round: int
    completed_rounds: int
    consecutive_stalls: int
    active_elapsed_seconds: float
    stop_reason: str | None
    pending_steering: tuple[str, ...]
    steering_history: tuple[str, ...]
    rounds: tuple[GoalRoundRecord, ...]
    total_files: tuple[FileChange, ...]
    last_feedback: str | None


# ---- events ---------------------------------------------------------------------


@dataclass(frozen=True)
class GoalStarted:
    snapshot: GoalSnapshot


@dataclass(frozen=True)
class GoalRoundStarted:
    round_no: int
    max_rounds: int
    steering: tuple[str, ...]


@dataclass(frozen=True)
class GoalWorkerEvent:
    """One worker-turn event passed through for live presentation."""

    round_no: int
    event: Any  # a core.agent_loop TurnEvent


@dataclass(frozen=True)
class GoalCheckStarted:
    round_no: int
    index: int
    total: int
    command: str


@dataclass(frozen=True)
class GoalCheckFinished:
    round_no: int
    index: int
    total: int
    outcome: CheckOutcome


@dataclass(frozen=True)
class GoalReviewStarted:
    round_no: int
    model_id: str


@dataclass(frozen=True)
class GoalReviewFinished:
    round_no: int
    verdict: ReviewVerdict


@dataclass(frozen=True)
class GoalStateChanged:
    snapshot: GoalSnapshot


GoalEvent = (
    GoalStarted
    | GoalRoundStarted
    | GoalWorkerEvent
    | GoalCheckStarted
    | GoalCheckFinished
    | GoalReviewStarted
    | GoalReviewFinished
    | GoalStateChanged
)


# ---- spec validation ---------------------------------------------------------------


def validate_goal_spec(criteria: GoalCriteria, budget: GoalBudget) -> None:
    """Validate checks and budget ranges; raises ``invalid_arguments``."""
    if not criteria.checks and not criteria.reviewer:
        raise SnowError(
            "invalid_arguments",
            "A goal needs at least one --check command or the independent"
            " reviewer (--no-review removes both).",
            next_steps=(
                "Add --check 'CMD', or drop --no-review to keep the reviewer.",
            ),
        )
    if len(criteria.checks) > MAX_GOAL_CHECKS:
        raise SnowError(
            "invalid_arguments",
            f"A goal accepts at most {MAX_GOAL_CHECKS} --check commands"
            f" (got {len(criteria.checks)}).",
        )
    for command in criteria.checks:
        if not isinstance(command, str) or not command.strip():
            raise SnowError(
                "invalid_arguments",
                "Every --check command must be a non-empty command string.",
            )
        if len(command) > MAX_BASH_COMMAND_CHARS:
            raise SnowError(
                "invalid_arguments",
                f"A --check command exceeds the {MAX_BASH_COMMAND_CHARS}-character"
                " limit.",
            )
    _validate_budget(budget)


def _validate_budget(budget: GoalBudget) -> None:
    ranges = (
        ("max_rounds", budget.max_rounds, 1, MAX_ROUNDS_LIMIT),
        ("max_stalls", budget.max_stalls, 1, MAX_STALLS_LIMIT),
        ("max_duration_seconds", budget.max_duration_seconds, MIN_DURATION_SECONDS, MAX_DURATION_SECONDS),
        ("check_timeout_seconds", budget.check_timeout_seconds, MIN_CHECK_TIMEOUT, MAX_CHECK_TIMEOUT),
    )
    for name, value, low, high in ranges:
        if not low <= value <= high:
            raise SnowError(
                "invalid_arguments",
                f"The goal budget {name} must be between {low:g} and {high:g}"
                f" (got {value:g}).",
            )


# ---- excerpts and noise normalization ---------------------------------------------


def clip_head_tail(text: str, budget: int) -> tuple[str, bool]:
    """Keep the head and the true tail of ``text`` within ``budget`` bytes.

    Returns ``(text, truncated)``; the skipped middle carries an explicit
    marker so downstream consumers know output was cut.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text, False
    head_budget = budget // 2
    tail_budget = budget - head_budget
    head = encoded[:head_budget].decode("utf-8", errors="ignore")
    tail = encoded[len(encoded) - tail_budget :].decode("utf-8", errors="ignore")
    skipped = len(encoded) - head_budget - tail_budget
    return f"{head}\n[... {skipped} bytes skipped ...]\n{tail}", True


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_NOISE_RES = (
    re.compile(r"(?:/private)?/var/folders/[^\s'\"<>]+"),
    re.compile(r"(?:/private)?/tmp/[^\s'\"<>]+"),
    re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?"),
    re.compile(r"\b\d{2}:\d{2}:\d{2}\b"),
    re.compile(r"\b\d+(?:\.\d+)?(?:ms|us|s)\b"),
)


def normalize_error_text(text: str, *, tail_chars: int = 1024) -> str:
    """Strip volatile noise (ANSI, temp paths, timestamps, durations) and tail."""
    cleaned = _ANSI_RE.sub("", text)
    for pattern in _NOISE_RES:
        cleaned = pattern.sub("…", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) <= tail_chars:
        return cleaned
    return "…" + cleaned[-tail_chars:]


def compute_failure_fingerprint(
    checks: tuple[CheckOutcome, ...], review: ReviewVerdict | None
) -> str | None:
    """SHA-256 over the round's normalized failure signals; ``None`` when passed."""
    failed = [
        (
            check.command,
            check.exit_code,
            check.timed_out,
            normalize_error_text(check.stderr_excerpt or check.stdout_excerpt),
        )
        for check in checks
        if not check.passed
    ]
    if review is None:
        if not failed:
            return None
        review_part: tuple[str, ...] = ()
    else:
        review_part = (review.verdict, *sorted(review.gaps))
        if review.verdict == "achieved":
            return None
    payload = json.dumps({"checks": failed, "review": list(review_part)})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def is_round_stalled(
    record: GoalRoundRecord,
    previous: GoalRoundRecord | None,
    *,
    git_changed: bool,
) -> bool:
    """Whether this not-yet-achieved round made no progress toward the goal.

    A round is progressed when it changed tracked files, passed more checks,
    changed the git workspace, or gained new goal-relevant insights (such as
    newly eliminated necessary hypotheses). Repeating the previous round's
    failure fingerprint without new goal-relevant insight counts as stalled.
    """
    passed_before = previous.passed_checks if previous is not None else 0
    has_goal_insight = record.goal_progress
    zero_output = (
        len(record.files) == 0
        and record.passed_checks <= passed_before
        and not git_changed
        and not has_goal_insight
    )
    repeated = (
        previous is not None
        and record.failure_fingerprint is not None
        and record.failure_fingerprint == previous.failure_fingerprint
        and not has_goal_insight
    )
    return zero_output or repeated


# ---- reviewer verdict parsing -------------------------------------------------------

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


def _balanced_json_candidates(text: str) -> list[str]:
    """Every balanced ``{...}`` block (last one first), honoring strings.

    A stack of open-brace positions keeps stray braces in prose from
    hiding the real object: each ``}`` closes the innermost open block,
    so the model's JSON object is always one of the candidates.
    """
    candidates: list[str] = []
    stack: list[int] = []
    in_string = False
    escape = False
    for index, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append(index)
        elif char == "}" and stack:
            start = stack.pop()
            candidates.append(text[start : index + 1])
    candidates.reverse()  # last block first
    return candidates


def _extract_verdict_json(text: str) -> dict[str, Any] | None:
    candidates = [text.strip(), *reversed(_JSON_FENCE_RE.findall(text))]
    candidates.extend(_balanced_json_candidates(text))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _verdict_items(raw: Any) -> tuple[str, ...]:
    """Normalized string-list field, capped and clipped."""
    if not isinstance(raw, list):
        return ()
    items = [
        item[:MAX_VERDICT_ITEM_CHARS] if isinstance(item, str) else str(item)
        for item in raw[:MAX_VERDICT_ITEMS]
    ]
    return tuple(item for item in items if item.strip())


def parse_review_verdict(text: str) -> ReviewVerdict | None:
    """Parse one reviewer reply into a verdict; ``None`` when unparseable.

    Fail-closed: ``achieved`` with non-empty ``gaps`` downgrades to
    ``continue`` (the summary notes the downgrade), and ``continue`` /
    ``blocked`` without gaps fall back to the summary so the next round or a
    human always has something concrete to act on.
    """
    data = _extract_verdict_json(text)
    if data is None:
        return None
    verdict = data.get("verdict")
    summary = data.get("summary")
    if verdict not in ("achieved", "continue", "blocked"):
        return None
    if not isinstance(summary, str) or not summary.strip():
        return None
    gaps = _verdict_items(data.get("gaps"))
    evidence = _verdict_items(data.get("evidence"))
    if verdict == "achieved" and gaps:
        verdict = "continue"
        summary = f"{summary.strip()} (downgraded: reviewer listed unresolved gaps)"
    if verdict in ("continue", "blocked") and not gaps:
        gaps = (summary.strip()[:MAX_VERDICT_ITEM_CHARS],)
    return ReviewVerdict(
        verdict=verdict,
        summary=summary.strip()[:2000],
        gaps=gaps,
        evidence=evidence,
    )


REVIEW_FALLBACK_VERDICT = ReviewVerdict(
    verdict="continue",
    summary="Reviewer output was not valid structured JSON.",
    gaps=("Verify all goal requirements and make evidence explicit in workspace files.",),
    evidence=(),
    parse_fallback=True,
)


# ---- prompts ------------------------------------------------------------------------


def _check_lines(checks: tuple[str, ...]) -> str:
    return "\n".join(f"  {index}. `{command}`" for index, command in enumerate(checks, 1))


def build_initial_goal_prompt(
    objective: str, criteria: GoalCriteria, budget: GoalBudget
) -> str:
    """Round 1 prompt: the goal, the acceptance criteria and the loop rules."""
    parts = [
        f"[Goal Round 1/{budget.max_rounds}]",
        "",
        "Work toward this goal:",
        "",
        objective,
        "",
        "Completion criteria, verified after every round:",
    ]
    if criteria.checks:
        parts.append("Deterministic checks that must all exit 0:")
        parts.append(_check_lines(criteria.checks))
    if criteria.reviewer:
        parts.append(
            "An independent read-only reviewer will inspect the workspace"
            " against the goal and report gaps; it does not trust your"
            " summary, so make the result verifiable in the files themselves."
        )
    parts.append(
        "Implement the goal now. Run the checks yourself with Bash while you"
        " work, fix what they report, and finish the round with a short"
        " factual summary of what changed."
    )
    return "\n".join(parts)


def build_next_round_prompt(
    *,
    objective: str,
    round_no: int,
    budget: GoalBudget,
    steering: tuple[str, ...],
    checks: tuple[CheckOutcome, ...],
    review: ReviewVerdict | None,
) -> str:
    """Round k >= 2 prompt: steering first, then the round's failure findings."""
    parts = [
        f"[Goal Round {round_no}/{budget.max_rounds}]",
        "",
    ]
    if steering:
        parts.append("Highest priority - new user steering, satisfy it first:")
        for index, item in enumerate(steering, 1):
            parts.append(f"  {index}. {item}")
        parts.append("")
    failed = [check for check in checks if not check.passed]
    if failed:
        parts.append("Deterministic check failures from the last round:")
        for check in failed:
            label = "timed out" if check.timed_out else f"exit {check.exit_code}"
            parts.append(f"  - `{check.command}` -> {label}")
            tail = normalize_error_text(check.stderr_excerpt or check.stdout_excerpt, tail_chars=600)
            if tail:
                rows = tail.splitlines()[:8]
                parts.extend(f"    {row}" for row in rows)
        parts.append("")
    if review is not None and review.verdict != "achieved":
        parts.append(f"Independent review verdict: {review.verdict}")
        parts.append(f"Summary: {review.summary}")
        if review.gaps:
            parts.append("Gaps to close:")
            for index, gap in enumerate(review.gaps, 1):
                parts.append(f"  {index}. {gap}")
        parts.append("")
    parts.append(f"Goal reminder: {objective}")
    if failed or (review is not None and review.verdict != "achieved"):
        parts.append(
            "Fix the listed gaps and failing checks directly, avoid repeating"
            " attempts that already failed the same way, run the checks yourself,"
            " and end with a short factual summary."
        )
    else:
        # Only steering is new: the checks and the review already passed.
        parts.append(
            "The checks and the review passed before this steering: apply the"
            " new steering without breaking them, run the checks yourself, and"
            " end with a short factual summary."
        )
    return "\n".join(parts)


def build_reviewer_prompt(
    *,
    objective: str,
    steering_history: tuple[str, ...],
    round_no: int,
    files_this_round: tuple[FileChange, ...],
    total_files: tuple[FileChange, ...],
    worker_reply_preview: str,
    checks: tuple[CheckOutcome, ...],
    worker_stall_reason: str | None = None,
) -> str:
    """The reviewer's structured prompt: evidence over self-reporting."""
    def _files(files: tuple[FileChange, ...]) -> str:
        if not files:
            return "  (none reported)"
        return "\n".join(f"  - {item.path} ({item.change})" for item in files)

    parts = [
        "You are an independent, read-only reviewer for an iterative"
        " goal. Verify claims against the workspace yourself with Glob, Grep"
        " and Read; never trust the worker's summary alone.",
        "",
        f"Goal (round {round_no}):",
        objective,
        "",
    ]
    if steering_history:
        parts.append("User steering that has been applied (all must be satisfied):")
        for item in steering_history:
            parts.append(f"  - {item}")
        parts.append("")
    parts.append("Files changed in this round:")
    parts.append(_files(files_this_round))
    parts.append("All files changed for this goal so far:")
    parts.append(_files(total_files))
    if checks:
        parts.append("Deterministic check results:")
        for check in checks:
            label = "timed out" if check.timed_out else f"exit {check.exit_code}"
            parts.append(f"  - `{check.command}` -> {label} ({check.duration_ms}ms)")
    if worker_stall_reason:
        parts.append(
            f"Worker round stopped early due to stall ({worker_stall_reason});"
            " judge from the workspace, checks and collected findings whether"
            " the goal can already be delivered or list which key evidence /"
            " work is still missing."
        )
    parts.append("Worker's final reply or collected findings (preview):")
    parts.append(worker_reply_preview or "  (empty)")
    parts.append(
        "Check the goal's actual requirements against the workspace files"
        " and the check results (for analysis-only goals that forbid code"
        " changes, verify that the worker's evidence and recommendations"
        " match the actual code). Reply with ONLY one JSON object (it may be"
        ' wrapped in a ```json fence) of the form:\n'
        '{"verdict": "achieved | continue | blocked",'
        ' "summary": "<one objective sentence>",'
        ' "gaps": ["<unmet requirement, defect location or missing evidence>"],'
        ' "evidence": ["<file path / symbol / check you actually verified>"]}\n'
        'Use "achieved" only when every requirement is met with no open gaps,'
        ' "continue" with concrete gaps when work or evidence remains, and'
        ' "blocked" when only a human decision can proceed.'
    )
    return "\n".join(parts)


def build_reviewer_fix_prompt() -> str:
    """The one-shot format-repair prompt after an unparseable verdict."""
    return (
        "Your previous reply was not a valid verdict JSON object. Reply again"
        " with ONLY the JSON object, no other text:"
        ' {"verdict": "achieved | continue | blocked", "summary": "<...>",'
        ' "gaps": [...], "evidence": [...]}'
    )


# ---- state machine -------------------------------------------------------------------


class GoalStateMachine:
    """Mutable goal state with monotonic active-time accounting.

    The single owner of round accounting, steering queues, stall counters
    and the working/verifying timer (paused time never accumulates). The
    orchestrator drives it; UIs read :meth:`snapshot`.
    """

    def __init__(self, *, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        validate_goal_spec(criteria, budget)
        self.goal_id = _GOAL_ID_PREFIX + secrets.token_hex(6)
        self.objective = objective
        self.criteria = criteria
        self.budget = budget
        self.status: GoalStatus = "idle"
        self.verify_phase: VerifyPhase | None = None
        self.current_round = 0
        self.completed_rounds = 0
        self.consecutive_stalls = 0
        self.stop_reason: str | None = None
        self.pending_steering: list[str] = []
        self.steering_history: tuple[str, ...] = ()
        self.rounds: list[GoalRoundRecord] = []
        self.total_files: list[FileChange] = []
        self.last_feedback: str | None = None
        self.paused_mid_verify = False
        self.intervened_while_paused = False
        self.applied_steering: tuple[str, ...] = ()
        self.staged_reply_preview = ""
        self.staged_files: tuple[FileChange, ...] = ()
        self._active_since: float | None = None
        self.active_elapsed_seconds = 0.0

    # ---- time accounting ---------------------------------------------------------

    def _enter_active(self) -> None:
        if self._active_since is None:
            self._active_since = time.monotonic()

    def _exit_active(self) -> None:
        if self._active_since is not None:
            self.active_elapsed_seconds += time.monotonic() - self._active_since
            self._active_since = None

    def active_elapsed(self) -> float:
        """Accumulated active seconds plus the running phase so far."""
        if self._active_since is None:
            return self.active_elapsed_seconds
        return self.active_elapsed_seconds + (time.monotonic() - self._active_since)

    def set_model_waiting(self, waiting: bool) -> None:
        """Exclude provider recovery waits from the active duration budget."""
        if waiting:
            self._exit_active()
        elif self.status in ("working", "verifying"):
            self._enter_active()

    def remaining_seconds(self) -> float:
        """Active seconds left before the duration budget stops the loop."""
        return self.budget.max_duration_seconds - self.active_elapsed()

    # ---- transitions ---------------------------------------------------------------

    def start(self) -> None:
        """Fresh start: round 1 begins working."""
        self.status = "working"
        self.current_round = 1
        self.stop_reason = None
        self._enter_active()

    def begin_verify(self, phase: VerifyPhase) -> None:
        self.status = "verifying"
        self.verify_phase = phase
        self._enter_active()

    def take_steering(self) -> tuple[str, ...]:
        """Consume pending steering for the upcoming round (history-ordered)."""
        items = tuple(self.pending_steering)
        self.pending_steering = []
        self.steering_history = self.steering_history + items
        self.applied_steering = items
        return items

    def add_steering(self, texts: tuple[str, ...]) -> None:
        self.pending_steering.extend(item for item in texts if item.strip())

    def finish_round(self, record: GoalRoundRecord) -> None:
        """Record a completed round; stalled rounds advance the stall counter."""
        self.staged_reply_preview = ""
        self.staged_files = ()
        self.rounds.append(record)
        self.completed_rounds = max(self.completed_rounds, record.round_no)
        self.consecutive_stalls = self.consecutive_stalls + 1 if record.stalled else 0
        known = {item.path for item in self.total_files}
        self.total_files.extend(item for item in record.files if item.path not in known)
        self.verify_phase = None
        self.last_feedback = record.review.summary if record.review is not None else None

    def advance_round(self) -> None:
        """Move to the next worker round (budget check is the caller's job)."""
        self.current_round += 1
        self.status = "working"
        self.verify_phase = None
        self._enter_active()

    def pause(self, reason: str) -> None:
        """Pause safely: timer stops, phase bookkeeping kept for resume."""
        self._exit_active()
        self.paused_mid_verify = self.status == "verifying" and self.verify_phase is not None
        self.status = "paused"
        self.stop_reason = reason

    def achieve(self) -> None:
        self._exit_active()
        self.status = "achieved"
        self.verify_phase = None
        self.stop_reason = STOP_ACHIEVED

    def fail(self, reason: str) -> None:
        self._exit_active()
        self.status = "failed"
        self.verify_phase = None
        self.stop_reason = reason

    def merge_external_files(self, files: tuple[FileChange, ...]) -> None:
        """Merge files from an unfinished (cancelled) round into the totals."""
        known = {item.path for item in self.total_files}
        self.total_files.extend(item for item in files if item.path not in known)

    def stage_worker_result(self, reply_preview: str, files: tuple[FileChange, ...]) -> None:
        """Keep the finished worker turn's result until the round completes.

        Pausing mid-verify must not lose the round's worker output: the
        staged values feed ``finish_round`` after verification (also across a
        ``/goal resume`` that re-runs the verification).
        """
        self.staged_reply_preview = reply_preview
        self.staged_files = files

    def take_staged_result(self) -> tuple[str, tuple[FileChange, ...]]:
        staged = (self.staged_reply_preview, self.staged_files)
        self.staged_reply_preview = ""
        self.staged_files = ()
        return staged

    def resume(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
    ) -> str:
        """Validate and apply budget extensions; returns the resume mode.

        ``"verify"`` re-runs the interrupted round's verification (pause hit
        mid-verify and nothing changed meanwhile); ``"round"`` starts the
        next worker round (fresh work, steering or a manual intervention
        happened while paused). Raises ``invalid_arguments`` when a reached
        budget is not extended.
        """
        if self.status != "paused":
            raise SnowError(
                "invalid_arguments",
                "The goal is not paused; /goal resume only continues a paused goal.",
            )
        if max_rounds is not None:
            if not 1 <= max_rounds <= MAX_ROUNDS_LIMIT:
                raise SnowError(
                    "invalid_arguments",
                    f"--max-rounds must be between 1 and {MAX_ROUNDS_LIMIT}.",
                )
        if max_stalls is not None and not 1 <= max_stalls <= MAX_STALLS_LIMIT:
            raise SnowError(
                "invalid_arguments",
                f"--max-stalls must be between 1 and {MAX_STALLS_LIMIT}.",
            )
        if max_duration_seconds is not None and not (
            MIN_DURATION_SECONDS <= max_duration_seconds <= MAX_DURATION_SECONDS
        ):
            raise SnowError(
                "invalid_arguments",
                f"--max-duration must be between {MIN_DURATION_SECONDS:g}s"
                f" and {MAX_DURATION_SECONDS:g}s.",
            )
        if self.stop_reason in (STOP_MAX_ROUNDS, STOP_STEERING_AT_BUDGET) and (
            max_rounds is None or max_rounds <= self.budget.max_rounds
        ):
            # Both reasons exhausted the round budget; the steering that is
            # still waiting for a round is kept and applied once extended.
            waiting = (
                f" ({len(self.pending_steering)} steering item(s) waiting for a round)"
                if self.pending_steering
                else ""
            )
            raise SnowError(
                "invalid_arguments",
                f"goal reached max_rounds"
                f" ({self.completed_rounds}/{self.budget.max_rounds}){waiting};"
                " run /goal resume --max-rounds N to extend.",
                next_steps=(
                    f"Run /goal resume --max-rounds {self.budget.max_rounds + 4}"
                    " (or a higher N) to continue.",
                ),
            )
        if self.stop_reason == STOP_MAX_DURATION and (
            max_duration_seconds is None
            or max_duration_seconds <= self.active_elapsed()
        ):
            raise SnowError(
                "invalid_arguments",
                "goal reached max_duration;"
                " run /goal resume --max-duration DUR to extend.",
                next_steps=(
                    "Run /goal resume --max-duration 45m (or a higher duration)"
                    " to continue.",
                ),
            )
        updates: dict[str, Any] = {}
        if max_rounds is not None and max_rounds > self.budget.max_rounds:
            updates["max_rounds"] = max_rounds
        if max_stalls is not None and max_stalls > self.budget.max_stalls:
            updates["max_stalls"] = max_stalls
        if max_duration_seconds is not None and (
            max_duration_seconds > self.budget.max_duration_seconds
        ):
            updates["max_duration_seconds"] = max_duration_seconds
        if updates:
            self.budget = replace(self.budget, **updates)
        mode = "verify" if (self.paused_mid_verify and not self.intervened_while_paused) else "round"
        self.paused_mid_verify = False
        self.intervened_while_paused = False
        self.consecutive_stalls = 0
        if mode == "verify":
            phase: VerifyPhase = self.verify_phase or "checks"
            self.begin_verify(phase)
        else:
            self.advance_round()
        return mode

    def snapshot(self) -> GoalSnapshot:
        """The frozen view of the current goal state."""
        return GoalSnapshot(
            goal_id=self.goal_id,
            objective=self.objective,
            criteria=self.criteria,
            budget=self.budget,
            status=self.status,
            verify_phase=self.verify_phase,
            current_round=self.current_round,
            completed_rounds=self.completed_rounds,
            consecutive_stalls=self.consecutive_stalls,
            active_elapsed_seconds=self.active_elapsed(),
            stop_reason=self.stop_reason,
            pending_steering=tuple(self.pending_steering),
            steering_history=self.steering_history,
            rounds=tuple(self.rounds),
            total_files=tuple(self.total_files),
            last_feedback=self.last_feedback,
        )


# ---- JSON output -------------------------------------------------------------------


def check_to_public_dict(outcome: CheckOutcome) -> dict[str, Any]:
    return {
        "command": outcome.command,
        "exit_code": outcome.exit_code,
        "timed_out": outcome.timed_out,
        "passed": outcome.passed,
        "duration_ms": outcome.duration_ms,
        "stdout_excerpt": outcome.stdout_excerpt,
        "stderr_excerpt": outcome.stderr_excerpt,
        "truncated": outcome.truncated,
    }


def review_to_public_dict(verdict: ReviewVerdict | None) -> dict[str, Any] | None:
    if verdict is None:
        return None
    return {
        "verdict": verdict.verdict,
        "summary": verdict.summary,
        "gaps": list(verdict.gaps),
        "evidence": list(verdict.evidence),
        "parse_fallback": verdict.parse_fallback,
    }


def round_to_public_dict(record: GoalRoundRecord) -> dict[str, Any]:
    data: dict[str, Any] = {
        "round_no": record.round_no,
        "files": [{"path": item.path, "change": item.change} for item in record.files],
        "checks": [check_to_public_dict(item) for item in record.checks],
        "review": review_to_public_dict(record.review),
        "stalled": record.stalled,
        "goal_progress": record.goal_progress,
        "duration_ms": record.duration_ms,
        "steering_applied": list(record.steering_applied),
    }
    if record.worker_stall_reason is not None:
        data["worker_stall_reason"] = record.worker_stall_reason
    return data


def goal_to_public_dict(snapshot: GoalSnapshot) -> dict[str, Any]:
    """The ``goal`` object of ``agent run --goal --json`` and error details."""
    last = snapshot.rounds[-1] if snapshot.rounds else None
    return {
        "goal_id": snapshot.goal_id,
        "status": snapshot.status,
        "stop_reason": snapshot.stop_reason,
        "current_round": snapshot.current_round,
        "rounds_completed": snapshot.completed_rounds,
        "max_rounds": snapshot.budget.max_rounds,
        "stalls": snapshot.consecutive_stalls,
        "max_stalls": snapshot.budget.max_stalls,
        "elapsed_seconds": round(snapshot.active_elapsed_seconds, 3),
        "max_duration_seconds": snapshot.budget.max_duration_seconds,
        "checks": [check_to_public_dict(item) for item in last.checks] if last else [],
        "review": review_to_public_dict(last.review) if last else None,
        "rounds": [round_to_public_dict(item) for item in snapshot.rounds],
        "pending_steering": len(snapshot.pending_steering),
    }
