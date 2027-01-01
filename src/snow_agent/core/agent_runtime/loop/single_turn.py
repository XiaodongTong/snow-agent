"""Single-turn execution, stream exhaustion and single-point persistence commit."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, Literal

from ...agent_background import BackgroundDelivery, background_delivery_id
from ...agent_events import (
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
)
from ...agent_inbox import InboxItem
from ...agent_models import ModelEntry, ThinkingChoice, read_api_key
from ...agent_usage import ContextUsageSnapshot, attach_requested_usage
from ...errors import SnowError
from ...logutil import log_event
from ..state import TurnSource


def files_payload(files: Any) -> tuple[dict[str, str], ...]:
    """Normalize ``FileChange`` or dict entries to immutable ``{path, change}`` dicts."""
    result: list[dict[str, str]] = []
    for item in files or ():
        if isinstance(item, dict):
            result.append({"path": str(item["path"]), "change": str(item["change"])})
        else:
            result.append({"path": str(item.path), "change": str(item.change)})
    return tuple(result)


def merge_file_entries(
    existing: list[dict[str, str]], incoming: tuple[dict[str, str], ...] | list[dict[str, str]]
) -> None:
    """Merge changed-file dicts into ``existing`` in first-change order without duplicates."""
    seen = {item["path"] for item in existing}
    for item in incoming:
        if item["path"] not in seen:
            existing.append(dict(item))
            seen.add(item["path"])


@dataclass(frozen=True)
class TurnInput:
    """Explicit inputs for one root-session turn."""

    user_text: str
    model_text: str | None = None
    initial_notifications: tuple[BackgroundDelivery, ...] = ()
    resume: bool = False
    owner: Literal["turn", "goal"] = "turn"
    source: TurnSource = "user"


@dataclass(frozen=True)
class TurnExecutionResult:
    """Structured result of running and committing (or rolling back) one turn."""

    outcome: Literal["finished", "failed", "cancelled"]
    reply: str = ""
    files: tuple[dict[str, str], ...] = ()
    usage: ContextUsageSnapshot | None = None
    error: SnowError | None = None
    committed: bool = False
    turn_no: int | None = None
    persist_error: SnowError | None = None
    rolled_back_steers: tuple[InboxItem, ...] = ()
    rolled_back_notifications: tuple[BackgroundDelivery, ...] = ()
    terminal_event: TurnEvent | None = None
    pause_on_error: bool = True


@dataclass
class TurnOutcomeSlot:
    """Mutable holder populated once :func:`stream_single_turn` completes."""

    result: TurnExecutionResult | None = None


async def stream_single_turn(
    *,
    session: Any,
    entry: ModelEntry,
    thinking: ThinkingChoice | None,
    persistence: Any,
    turn: TurnInput,
    is_active: Callable[[], bool],
    is_stopping: Callable[[], bool],
    has_pending_inbox: Callable[[], bool],
    requeue_unclaimed: Callable[[tuple[BackgroundDelivery, ...]], None],
    on_committed: Callable[[dict[str, Any], TurnFinished], Awaitable[None]],
    on_persist_failed: Callable[[SnowError], Awaitable[None]],
    outcome_slot: TurnOutcomeSlot | None = None,
    key_reader: Callable[[ModelEntry], str] = read_api_key,
    api_key_override: str | None = None,
) -> AsyncIterator[tuple[TurnEvent, bool]]:
    """Yield ``(event, pause_on_error)`` for one turn and commit once on completion.

    Used by both regular turns (user, resumed, background) and Goal worker
    turns so stream exhaustion, error normalization, unclaimed-notification
    requeue and single-point persistence live in one place.
    """
    model = entry.id
    if turn.initial_notifications:
        log_event(
            "agent_turn_start",
            model=model,
            background_id=background_delivery_id(turn.initial_notifications[0]),
        )
    else:
        log_event("agent_turn_start", model=model)

    def _record(res: TurnExecutionResult) -> None:
        if outcome_slot is not None:
            outcome_slot.result = res

    if not is_active():
        if turn.initial_notifications:
            requeue_unclaimed(turn.initial_notifications)
        _record(
            TurnExecutionResult(
                outcome="cancelled",
                rolled_back_notifications=turn.initial_notifications,
            )
        )
        return

    stop_unfinished = getattr(persistence, "stop_unfinished", None)
    if is_stopping():
        if stop_unfinished is not None:
            stop_unfinished("cancelled")
        if turn.initial_notifications:
            requeue_unclaimed(turn.initial_notifications)
        event = TurnCancelled((), rolled_back_notifications=turn.initial_notifications)
        yield event, False
        _record(
            TurnExecutionResult(
                outcome="cancelled",
                rolled_back_notifications=turn.initial_notifications,
                error=_cancelled_error(()),
                terminal_event=event,
            )
        )
        return

    if api_key_override is not None:
        api_key = api_key_override
    else:
        try:
            api_key = key_reader(entry)
        except SnowError as err:
            if stop_unfinished is not None:
                stop_unfinished("failed", err.code)
            _attach_pending_details(err, persistence)
            if turn.initial_notifications:
                requeue_unclaimed(turn.initial_notifications)
            pause = has_pending_inbox()
            event = TurnFailed(
                err.code,
                err.message,
                tuple(err.next_steps or ()),
                (),
                rolled_back_notifications=turn.initial_notifications,
            )
            yield event, pause
            _record(
                TurnExecutionResult(
                    outcome="failed",
                    error=err,
                    rolled_back_notifications=turn.initial_notifications,
                    terminal_event=event,
                    pause_on_error=pause,
                )
            )
            return

    savepoint = getattr(session, "turn_savepoint", None)
    restore = savepoint() if persistence is not None and callable(savepoint) else None
    claimed = False
    terminal: TurnEvent | None = None
    try:
        # Closing a runtime can invalidate the turn while the model is streaming.
        # Join the stream's cleanup before releasing its tools.
        async with aclosing(_open_turn_stream(session, persistence, turn, api_key)) as stream:
            claimed = True
            async for event in stream:
                if not is_active():
                    _record(TurnExecutionResult(outcome="cancelled"))
                    return
                yield event, True
                if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
                    terminal = event
    except SnowError as err:
        if not claimed and turn.initial_notifications:
            requeue_unclaimed(turn.initial_notifications)
        if not is_active():
            _record(TurnExecutionResult(outcome="cancelled"))
            return
        if stop_unfinished is not None:
            stop_unfinished("failed", err.code)
        _attach_pending_details(err, persistence)
        rolled = turn.initial_notifications if not claimed else ()
        failure = TurnFailed(
            err.code,
            err.message,
            tuple(err.next_steps or ()),
            (),
            rolled_back_notifications=rolled,
        )
        yield failure, True
        _record(
            TurnExecutionResult(
                outcome="failed",
                error=err,
                rolled_back_notifications=rolled,
                terminal_event=failure,
            )
        )
        return
    except Exception:  # noqa: BLE001 - runtime must converge cleanly on broken streams
        if not claimed and turn.initial_notifications:
            requeue_unclaimed(turn.initial_notifications)
        if not is_active():
            _record(TurnExecutionResult(outcome="cancelled"))
            return
        if restore is not None:
            restore()
        err = SnowError(
            "model_request_failed",
            "The turn failed unexpectedly.",
            next_steps=("Retry the task; if it persists, switch models.",),
        )
        if stop_unfinished is not None:
            stop_unfinished("failed", err.code)
        _attach_pending_details(err, persistence)
        failure = TurnFailed(
            err.code,
            err.message,
            tuple(err.next_steps or ()),
            (),
            rolled_back_notifications=turn.initial_notifications,
        )
        yield failure, True
        _record(
            TurnExecutionResult(
                outcome="failed",
                error=err,
                rolled_back_notifications=failure.rolled_back_notifications,
                terminal_event=failure,
            )
        )
        return

    if not is_active():
        _record(TurnExecutionResult(outcome="cancelled"))
        return

    if terminal is None:
        err = SnowError(
            "model_stream_interrupted",
            "The agent turn ended without a terminal event.",
            next_steps=("Retry the task; if it persists, switch models.",),
        )
        if stop_unfinished is not None:
            stop_unfinished("failed", err.code)
        _attach_pending_details(err, persistence)
        failure = TurnFailed(err.code, err.message, tuple(err.next_steps or ()), ())
        yield failure, True
        _record(
            TurnExecutionResult(
                outcome="failed",
                error=err,
                terminal_event=failure,
            )
        )
        return

    if isinstance(terminal, TurnFinished):
        files = files_payload(terminal.files)
        usage = terminal.usage if terminal.usage is not None else getattr(
            session, "usage_snapshot", None
        )
        committed = False
        turn_no: int | None = None
        persist_error: SnowError | None = None
        if persistence is not None:
            try:
                stored = persistence.commit_finished_turn(
                    session,
                    user_text=turn.user_text,
                    reply=terminal.reply,
                    files=terminal.files,
                    **({"files_incomplete": True} if terminal.files_incomplete else {}),
                    entry=entry,
                    thinking=thinking,
                )
            except SnowError as err:
                persist_error = err
                persist_error.details.setdefault("files", [dict(item) for item in files])
            except Exception as exc:  # noqa: BLE001 - separate execution from save failure
                persist_error = SnowError(
                    "session_persist_failed",
                    "The finished turn could not be saved.",
                    next_steps=("Check disk space and permissions, then inspect the session.",),
                    details={"files": [dict(item) for item in files], "reason": str(exc)},
                )
            else:
                committed = True
                turn_no = int(stored["turn_no"])
                await on_committed(stored, terminal)
            if persist_error is not None:
                # The saved delta is now the only copy to add on retry.
                if restore is not None:
                    restore()
                if stop_unfinished is not None:
                    stop_unfinished("failed", "session_persist_failed")
                _attach_pending_details(persist_error, persistence)
                await on_persist_failed(persist_error)
        _record(
            TurnExecutionResult(
                outcome="finished",
                reply=terminal.reply,
                files=files,
                usage=usage,
                committed=committed,
                turn_no=turn_no,
                persist_error=persist_error,
                terminal_event=terminal,
            )
        )
        return

    if isinstance(terminal, TurnFailed):
        files = files_payload(terminal.files)
        usage = terminal.usage if terminal.usage is not None else getattr(
            session, "usage_snapshot", None
        )
        # The failure's own details (model, cause) travel with the envelope's.
        details: dict[str, Any] = dict(terminal.details or {})
        details["files"] = [dict(item) for item in files]
        if terminal.recovery is not None:
            details["recovery"] = terminal.recovery.public()
        attach_requested_usage(details, usage)
        err = SnowError(
            terminal.code,
            terminal.message,
            next_steps=tuple(terminal.next_steps or ()),
            details=details,
        )
        _attach_pending_details(err, persistence)
        _record(
            TurnExecutionResult(
                outcome="failed",
                files=files,
                usage=usage,
                error=err,
                rolled_back_steers=terminal.rolled_back_steers,
                rolled_back_notifications=terminal.rolled_back_notifications,
                terminal_event=terminal,
            )
        )
        return

    assert isinstance(terminal, TurnCancelled)
    files = files_payload(terminal.files)
    usage = terminal.usage if terminal.usage is not None else getattr(
        session, "usage_snapshot", None
    )
    cancel_err = _cancelled_error(files)
    _attach_pending_details(cancel_err, persistence)
    attach_requested_usage(cancel_err.details, usage)
    _record(
        TurnExecutionResult(
            outcome="cancelled",
            files=files,
            usage=usage,
            error=cancel_err,
            rolled_back_steers=terminal.rolled_back_steers,
            rolled_back_notifications=terminal.rolled_back_notifications,
            terminal_event=terminal,
        )
    )


def _open_turn_stream(
    session: Any, persistence: Any, turn: TurnInput, api_key: str
) -> Any:
    if persistence is not None:
        return persistence.run_turn(
            session,
            turn.user_text,
            api_key,
            model_text=turn.model_text,
            resume=turn.resume,
            initial_notifications=turn.initial_notifications,
            owner=turn.owner,
        )
    prompt = turn.model_text or turn.user_text
    if turn.initial_notifications:
        return session.run_turn(prompt, api_key, initial_notifications=turn.initial_notifications)
    return session.run_turn(prompt, api_key)


def _attach_pending_details(err: SnowError, persistence: Any) -> None:
    pending = getattr(persistence, "pending", None) if persistence is not None else None
    if pending is not None:
        sid = persistence.session_id
        err.details.setdefault("session_id", sid)
        if pending.recovery is not None:
            err.details.setdefault("recovery", pending.recovery.public())
        elif sid and not any(sid in step for step in err.next_steps):
            err.next_steps = (
                *err.next_steps,
                f"Resume with 'snow -p --session {sid}', or use /retry in chat.",
            )


def _cancelled_error(files: tuple[dict[str, str], ...]) -> SnowError:
    return SnowError(
        "turn_cancelled",
        "The agent turn was cancelled before the model answered.",
        next_steps=("Run the task again, or submit a smaller one.",),
        details={"files": [dict(item) for item in files]},
    )


__all__ = [
    "TurnExecutionResult",
    "TurnInput",
    "TurnOutcomeSlot",
    "files_payload",
    "merge_file_entries",
    "stream_single_turn",
]
