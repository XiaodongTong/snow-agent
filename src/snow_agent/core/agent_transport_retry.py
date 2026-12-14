"""In-turn retry for a transport blip that did not finish the model response.

A dropped connection or a stream that ends without a completion signal is
retried a few times with a short backoff. The turn keeps going and no error
is shown. Cancellation and a pending steer end the wait immediately. Auth,
HTTP status, quota, stall timeout and context overflow are not retried here.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .errors import SnowError
from .logutil import log_event

#: Backoff before each automatic retry of one model request. A later success
#: in the same turn starts the budget over, so separate blips each get it.
RETRY_DELAYS_S = (0.05, 0.25, 0.7)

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
        if self._used >= len(RETRY_DELAYS_S):
            return False
        delay = RETRY_DELAYS_S[self._used]
        self._used += 1
        log_event(
            "agent_transport_retry",
            attempt=self._used,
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
