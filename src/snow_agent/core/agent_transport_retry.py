"""In-turn retry for a transport blip that did not finish the model response.

Connection failures, incomplete streams and HTTP 529 share one retry budget.
Without ``agent.transport_retry_timeout`` in ``config.yaml``, each failing
model request retries up to three times using fixed backoff intervals. When a
positive timeout is configured, retries continue across the backoff schedule
(repeating the last interval) until that time window elapses. Cancellation and
a pending steer end the wait immediately. Auth, other HTTP statuses, quota,
stall timeout, context overflow and a certificate this machine cannot verify
are not retried here.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import CONFIG_FILENAME, read_section, resolve_config_dir
from .errors import SnowError
from .logutil import log_event
from .util import parse_duration

#: Backoff before each automatic retry of one model request. A later success
#: in the same turn starts the budget over, so separate blips each get it.
RETRY_DELAYS_S = (2.0, 4.0, 8.0)
HTTP_529_DELAYS_S = (1.0, 2.0, 4.0)

AGENT_CONFIG_SECTION = "agent"
TRANSPORT_RETRY_TIMEOUT_KEY = "transport_retry_timeout"

_TRANSIENT_CODES = frozenset({"model_stream_interrupted"})
_EPSILON_S = 1e-9


def parse_transport_retry_timeout(data: Any, config_path: Path) -> float | None:
    """Validate ``agent.transport_retry_timeout`` from ``config.yaml``."""
    if data is None:
        return None
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise SnowError(
            "config_invalid",
            f"The '{AGENT_CONFIG_SECTION}' section in {config_path} must be a YAML mapping.",
            next_steps=(
                f"Set '{AGENT_CONFIG_SECTION}.{TRANSPORT_RETRY_TIMEOUT_KEY}' in"
                " config.yaml to a positive duration such as 60s or 2m.",
            ),
            details={"config_path": str(config_path)},
        )
    raw = data.get(TRANSPORT_RETRY_TIMEOUT_KEY)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise _invalid_timeout(config_path, raw)
    if isinstance(raw, (int, float)):
        value = float(raw)
        if not math.isfinite(value) or value <= 0:
            raise _invalid_timeout(config_path, raw)
        return value
    if isinstance(raw, str):
        try:
            value = parse_duration(raw)
        except SnowError as err:
            raise _invalid_timeout(config_path, raw) from err
        if not math.isfinite(value) or value <= 0:
            raise _invalid_timeout(config_path, raw)
        return value
    raise _invalid_timeout(config_path, raw)


def load_transport_retry_timeout(base_dir: str | Path | None = None) -> float | None:
    """Read ``agent.transport_retry_timeout`` from ``config.yaml`` without side effects."""
    path = resolve_config_dir(base_dir) / CONFIG_FILENAME
    data = read_section(path, AGENT_CONFIG_SECTION, migrate=False)
    return parse_transport_retry_timeout(data, path)


def _invalid_timeout(config_path: Path, raw: Any) -> SnowError:
    return SnowError(
        "config_invalid",
        f"Invalid '{AGENT_CONFIG_SECTION}.{TRANSPORT_RETRY_TIMEOUT_KEY}' value {raw!r}"
        f" in {config_path}; expected a positive duration (e.g. 60s, 2m or 90).",
        next_steps=(
            f"Set '{AGENT_CONFIG_SECTION}.{TRANSPORT_RETRY_TIMEOUT_KEY}' in"
            " config.yaml to a positive duration such as 60s or 2m, or remove it.",
        ),
        details={"config_path": str(config_path)},
    )


class TransportRetries:
    """The retry budget of one user turn, reset after each finished request."""

    def __init__(
        self,
        *,
        timeout_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._clock = clock
        self._used = 0
        self._deadline: float | None = None

    @classmethod
    def from_config(
        cls,
        base_dir: str | Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> TransportRetries:
        resolved = base_dir if isinstance(base_dir, (str, Path)) else None
        return cls(timeout_s=load_transport_retry_timeout(resolved), clock=clock)

    def reset(self) -> None:
        self._used = 0
        self._deadline = None

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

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
        if cancel.is_set():
            return True
        status = failure.details.get("status_code") if failure is not None else None
        delays = HTTP_529_DELAYS_S if status == 529 else RETRY_DELAYS_S
        if not delays:
            return False
        max_attempts: int | None = None
        remaining_attempts: int | None = None
        remaining_s: float | None = None
        if self._timeout_s is None:
            if self._used >= len(delays):
                self._annotate_exhausted(failure, status)
                return False
            delay = float(delays[self._used])
            max_attempts = len(delays)
            remaining_attempts = len(delays) - self._used - 1
        else:
            now = self._now()
            if self._deadline is None:
                self._deadline = now + self._timeout_s
            remaining = self._deadline - now
            if remaining <= _EPSILON_S:
                self._annotate_exhausted(failure, status)
                return False
            base_delay = float(delays[min(self._used, len(delays) - 1)])
            if base_delay <= 0 and self._used >= len(delays):
                self._annotate_exhausted(failure, status)
                return False
            delay = min(base_delay, remaining)
            remaining_s = round(remaining, 3)

        self._used += 1
        log_event(
            "agent_transport_retry",
            attempt=self._used,
            max_attempts=max_attempts,
            remaining_attempts=remaining_attempts,
            status_code=status,
            delay_s=round(delay, 3),
            timeout_s=self._timeout_s,
            remaining_s=remaining_s,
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

    def _annotate_exhausted(self, failure: SnowError | None, status: Any) -> None:
        if status == 529 and failure is not None:
            failure.message += f" Automatic retries exhausted ({self._used} retries)."


def _retryable(failure: SnowError | None) -> bool:
    """A missing completion, a cut stream, or a connection that never started."""
    if failure is None:
        return True
    if failure.code in _TRANSIENT_CODES:
        return True
    return bool(failure.details.get("transient"))
