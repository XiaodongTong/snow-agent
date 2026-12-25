"""In-turn retry for a transport blip that did not finish the model response.

Connection failures, incomplete streams and HTTP 529 share one retry budget.
Cancellation and a pending steer end the wait immediately. Auth, other HTTP
statuses, quota, stall timeout, context overflow and a certificate this
machine cannot verify are not retried here.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .errors import SnowError
from .logutil import log_event

#: Backoff before each automatic retry of one model request. A later success
#: in the same turn starts the budget over, so separate blips each get it.
RETRY_DELAYS_S = (0.05, 0.25, 0.7)
HTTP_529_DELAYS_S = (1.0, 2.0, 4.0)

_TRANSIENT_CODES = frozenset({"model_stream_interrupted"})


class TransportRetries:
    """The retry budget of one user turn, reset after each finished request."""

    def __init__(self) -> None:
        self._used = 0

    def reset(self) -> None:
        self._used = 0

    async def again(
        self,
        failure: SnowError | None,
        incomplete: bool,
        cancel: asyncio.Event,
        inbox: Any,
    ) -> bool:
        """Whether to send the same request again. Sleeps out the backoff."""
        if not incomplete or not _retryable(failure):
            return False
        status = failure.details.get("status_code") if failure is not None else None
        delays = HTTP_529_DELAYS_S if status == 529 else RETRY_DELAYS_S
        if self._used >= len(delays):
            if status == 529 and failure is not None:
                failure.message += f" Automatic retries exhausted ({self._used} retries)."
            return False
        delay = delays[self._used]
        self._used += 1
        log_event(
            "agent_transport_retry",
            attempt=self._used,
            status_code=status,
            delay_s=delay,
            code=failure.code if failure is not None else "model_stream_interrupted",
        )
        if delay <= 0 or cancel.is_set() or inbox.has_steers:
            return True
        loop = asyncio.get_running_loop()
        tasks = [
            loop.create_task(asyncio.sleep(delay)),
            loop.create_task(cancel.wait()),
            loop.create_task(inbox.wait_for_steer()),
        ]
        try:
            await asyncio.wait(set(tasks), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return True


def _retryable(failure: SnowError | None) -> bool:
    """A missing completion, a cut stream, or a connection that never started."""
    if failure is None:
        return True
    if failure.code in _TRANSIENT_CODES:
        return True
    return bool(failure.details.get("transient"))
