"""Retry budgets and the durable boundary of a rejected model request."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any

from .agent_inbox import SessionInbox
from .agent_response import ResponseContinuation
from .agent_session_codec import deserialize_message, serialize_message
from .agent_tools import FileChange
from .errors import SnowError
from .model_limits import LimitSignal
from .model_messages import NeutralMessage

SHORT_RETRIES = 2
SHORT_WAIT_SECONDS = 120
DEFAULT_RETRY_SECONDS = 60
_REASONS = {
    "minute": "Model request or token rate limit",
    "window": "Model quota window exhausted",
    "budget": "Model balance or spending limit reached",
    "unknown": "Model limit reason unconfirmed",
}


@dataclass(frozen=True)
class Recovery:
    kind: str
    retry_at: float | None = None
    short_attempts: int = 0
    short_seconds: float = 0
    deferred: tuple[str, ...] = ()
    windows: tuple[str, ...] = ()
    waiting: bool = False

    @property
    def reason(self) -> str:
        suffix = f" ({', '.join(self.windows)})" if self.windows else ""
        return _REASONS[self.kind] + suffix

    @property
    def deadline(self) -> str | None:
        if self.retry_at is None:
            return None
        return datetime.fromtimestamp(self.retry_at, timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")

    def keeps_wait(self, forced: bool, signal: LimitSignal) -> bool:
        """Whether a probe a steer forced hit the same short wait's limit.

        User input does not spend the automatic retries: the same limit
        re-arms that wait. A deferred probe still counts.
        """
        return (
            forced and self.waiting and not self.deferred and signal.kind == self.kind
        )

    def public(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "state": "waiting" if self.waiting else "paused",
            "retry_at": self.deadline, "windows": list(self.windows),
        }

    def error(self, *, pending: bool) -> SnowError:
        action = (
            "Add credits or adjust the provider's spending limit."
            if self.kind == "budget" else "Check the provider's quota before retrying."
        )
        resume = (
            "Use /retry in chat or reopen the saved session to retry the request."
            if pending else "Retry after the provider restores access."
        )
        deadline = f" Earliest retry: {self.deadline}." if self.deadline else ""
        return SnowError(
            "model_quota_exhausted" if self.kind == "budget" else "model_rate_limited",
            f"{self.reason}.{deadline}",
            next_steps=(action, resume),
            details={"recovery": self.public()},
        )


def schedule_retry(
    signal: LimitSignal, previous: Recovery | None, *, now: float | None = None
) -> Recovery:
    now = time.time() if now is None else now
    attempts = previous.short_attempts if previous else 0
    spent = previous.short_seconds if previous else 0
    deferred = previous.deferred if previous else ()
    at = signal.retry_at
    state = Recovery(signal.kind, at, attempts, spent, deferred, signal.windows)
    if signal.kind == "budget" or (signal.kind == "window" and at is None):
        return state
    target = at if at is not None else now + DEFAULT_RETRY_SECONDS
    delay = max(0, target - now)
    if signal.kind != "window" and attempts < SHORT_RETRIES and spent + delay <= SHORT_WAIT_SECONDS:
        return replace(
            state, retry_at=target, short_attempts=attempts + 1,
            short_seconds=spent + delay, waiting=True,
        )
    # A server deadline beyond the short budget gets a deferred probe. For a
    # plan, newly reported windows may each extend recovery once.
    keys = signal.windows or (signal.kind,)
    exceeds_short_wait = delay > SHORT_WAIT_SECONDS or (
        attempts < SHORT_RETRIES and spent + delay > SHORT_WAIT_SECONDS
    )
    if at is not None and (signal.kind == "window" or exceeds_short_wait):
        new_window = any(key not in deferred for key in keys)
        renewed_deadline = (
            signal.kind == "window" and not signal.estimated and delay >= DEFAULT_RETRY_SECONDS
        )
        if new_window or renewed_deadline:
            return replace(state, deferred=tuple(sorted(set(deferred + keys))), waiting=True)
    return state


async def _wait_until(retry_at: float, cancel: asyncio.Event) -> None:
    while not cancel.is_set():
        delay = retry_at - time.time()
        if delay <= 0:
            return
        try:
            await asyncio.wait_for(cancel.wait(), timeout=min(delay, 60))
        except asyncio.TimeoutError:
            pass


async def wait_for_retry(
    retry_at: float, cancel: asyncio.Event, inbox: SessionInbox | None = None
) -> bool:
    """Wait on the cancel signal with a wall-clock deadline, or for a steer.

    Returns whether a steer is pending: it ends the wait, so the request is
    retried at once with it instead of holding the user's input to the
    deadline. The caller checks the cancel signal itself.
    """
    if inbox is None:
        await _wait_until(retry_at, cancel)
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.create_task(_wait_until(retry_at, cancel))
    steer = loop.create_task(inbox.wait_for_steer())
    try:
        await asyncio.wait({deadline, steer}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        deadline.cancel()
        steer.cancel()
        await asyncio.gather(deadline, steer, return_exceptions=True)
    return inbox.has_steers


@dataclass(frozen=True)
class PendingRequest:
    recovery: Recovery
    messages: tuple[NeutralMessage, ...]
    files: tuple[FileChange, ...]
    user_text: str
    mode: str
    owner: str = "turn"
    continuation: ResponseContinuation = ResponseContinuation()


SaveRecovery = Callable[[PendingRequest | None], None]


def encode_pending(request: PendingRequest) -> str:
    return json.dumps(
        {
            "recovery": asdict(request.recovery),
            "messages": [json.loads(serialize_message(msg)) for msg in request.messages],
            "files": [asdict(file) for file in request.files],
            "user_text": request.user_text,
            "mode": request.mode,
            "owner": request.owner,
            "continuation": asdict(request.continuation),
        },
        ensure_ascii=False,
    )


def decode_pending(payload: str) -> PendingRequest:
    try:
        data = json.loads(payload)
        state = dict(data["recovery"])
        state["windows"] = tuple(state["windows"])
        state["deferred"] = tuple(state["deferred"])
        recovery = Recovery(**state)
        if recovery.kind not in _REASONS or not isinstance(data["user_text"], str):
            raise ValueError
        messages = tuple(
            deserialize_message(json.dumps(msg)) for msg in data["messages"]
        )
        if not messages or data["mode"] not in {"auto", "plan"}:
            raise ValueError
        files = tuple(FileChange(**item) for item in data["files"])
        return PendingRequest(
            recovery, messages, files, data["user_text"], data["mode"], data["owner"],
            ResponseContinuation(**data.get("continuation", {})),
        )
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise SnowError("session_corrupt", "The saved model request could not be read.") from err
