"""Retry budgets and the durable boundary of a rejected model request."""

from __future__ import annotations

import asyncio
import json
import random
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

RETRY_DELAYS = (5, 10, 20, 30)
SHORT_WAIT_SECONDS = 120
MINUTE_SECONDS = 60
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
    def suspected_window(self) -> bool:
        # A scheduled delay is not evidence until its probe also fails.
        return self.kind == "unknown" and not self.waiting and self.short_seconds >= MINUTE_SECONDS

    @property
    def reason(self) -> str:
        if self.suspected_window:
            return "Repeated rate limits, possibly a longer quota window"
        if self.kind == "unknown" and self.waiting and not self.deferred:
            if self.short_attempts == 1:
                return "Possible temporary rate limit"
            return "Repeated rate limit"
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
        result = {
            "kind": self.kind, "state": "waiting" if self.waiting else "paused",
            "retry_at": self.deadline, "windows": list(self.windows),
        }
        if self.suspected_window:
            result["suspected_window"] = True
        return result

    def error(self, *, pending: bool) -> SnowError:
        action = (
            "Add credits or adjust the provider's spending limit."
            if self.kind == "budget" else "Check the provider's quota before retrying."
        )
        if self.suspected_window:
            action = "Check the provider's quota reset time or switch models before retrying."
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
    delay = max(0, at - now) if at is not None else None
    if signal.kind != "window" and not deferred and attempts < len(RETRY_DELAYS):
        if delay is None:
            # Jitter the fallback only. Respect a provider deadline exactly.
            delay = RETRY_DELAYS[attempts] * random.uniform(1, 1.1)
        if spent + delay <= SHORT_WAIT_SECONDS:
            return replace(
                state, retry_at=now + delay, short_attempts=attempts + 1,
                short_seconds=spent + delay, waiting=True,
            )
    if signal.kind != "window":
        if at is not None and not deferred and at - now > SHORT_WAIT_SECONDS:
            return replace(state, deferred=(signal.kind,), waiting=True)
        return state
    # Probe each named window once. Allow one later confirmed deadline per
    # request, so a rolling Retry-After cannot keep moving the target forever.
    keys = signal.windows or (signal.kind,)
    if any(key not in deferred for key in keys):
        return replace(state, deferred=tuple(sorted(set(deferred + keys))), waiting=True)
    if (
        not signal.estimated and "renewed" not in deferred
        and previous is not None and previous.retry_at is not None
        and at is not None and at > previous.retry_at and at - now >= MINUTE_SECONDS
    ):
        return replace(state, deferred=(*deferred, "renewed"), waiting=True)
    # A repeated estimate is not a fresh deadline for a manual resume.
    return replace(state, retry_at=None) if signal.estimated else state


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
    """A paired turn delta. Only a model limit carries a retry schedule."""

    recovery: Recovery | None
    messages: tuple[NeutralMessage, ...]
    files: tuple[FileChange, ...]
    user_text: str
    mode: str
    owner: str = "turn"
    continuation: ResponseContinuation = ResponseContinuation()
    files_incomplete: bool = False

    def latest_reply(self) -> str:
        for message in reversed(self.messages):
            if message.role == "assistant" and (text := message.display_text()).strip():
                return text
        return ""


SaveRecovery = Callable[[PendingRequest | None], None]


def request_data(request: PendingRequest) -> dict[str, Any]:
    """The neutral turn delta shared by quota and interrupted-turn records."""
    # Older readers pass the nested continuation straight to its constructor.
    # They ignore optional fields on the outer request.
    continuation = asdict(request.continuation)
    empty = continuation.pop("empty_response")
    return {
        "messages": [json.loads(serialize_message(msg)) for msg in request.messages],
        "files": [asdict(file) for file in request.files],
        **({"files_incomplete": True} if request.files_incomplete else {}),
        "user_text": request.user_text,
        "mode": request.mode,
        "owner": request.owner,
        "continuation": continuation,
        **({"empty_limited_response": True} if empty else {}),
    }


def encode_pending(request: PendingRequest) -> str:
    if request.recovery is None:
        raise SnowError("session_corrupt", "A model limit request needs a recovery schedule.")
    return json.dumps(
        {"recovery": asdict(request.recovery), **request_data(request)}, ensure_ascii=False,
    )


def decode_pending(payload: str) -> PendingRequest:
    try:
        data = json.loads(payload)
        state = dict(data["recovery"])
        state["windows"] = tuple(state["windows"])
        state["deferred"] = tuple(state["deferred"])
        recovery = Recovery(**state)
        if recovery.kind not in _REASONS:
            raise ValueError
        return decode_request_data(data, recovery)
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise SnowError("session_corrupt", "The saved model request could not be read.") from err


def decode_request_data(data: dict[str, Any], recovery: Recovery | None) -> PendingRequest:
    """Read a paired turn delta from an already decoded storage document."""
    try:
        if not isinstance(data["user_text"], str):
            raise ValueError
        messages = tuple(
            deserialize_message(json.dumps(msg)) for msg in data["messages"]
        )
        if not messages or data["mode"] not in {"auto", "plan"}:
            raise ValueError
        files = tuple(FileChange(**item) for item in data["files"])
        continuation = ResponseContinuation(
            **data.get("continuation", {}),
            empty_response=data.get("empty_limited_response", False),
        )
        if continuation.needs_prompt and "empty_limited_response" not in data:
            # Older pauses have no marker. A retained answer would have to
            # follow the last tool result, possibly before a steer or notice.
            last = next((m for m in reversed(messages) if m.role != "user"), None)
            if last is None or last.role != "assistant" or not last.display_text().strip():
                continuation = replace(continuation, empty_response=True)
        return PendingRequest(
            recovery, messages, files, data["user_text"], data["mode"], data["owner"],
            continuation, files_incomplete=data.get("files_incomplete") is True,
        )
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise SnowError("session_corrupt", "The saved model request could not be read.") from err
