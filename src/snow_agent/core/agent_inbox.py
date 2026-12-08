"""Mid-turn steer and queued follow-up input for one built-in agent session.

A :class:`SessionInbox` holds the user input that arrives while a turn runs,
split into two delivery channels that must never be confused with the
cross-agent delegation task queue (SQLite + Task Daemon):

- ``steer``: mid-turn course corrections. They wake an unfinished model
  request or join the history at the next safe boundary. Anything left at
  the end starts the next turn first.
- ``queue``: follow-up messages. They stay pending for the whole turn and are
  delivered one-by-one as new turns from the idle boundary, after any steer.

The inbox lives in process memory only (never persisted), is accessed from
the single asyncio event-loop thread, and its consuming operations are
synchronous so they cannot interleave mid-drain. Item texts never reach logs.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from dataclasses import dataclass, replace
from typing import Literal

Delivery = Literal["steer", "queue"]

_DELIVERIES = ("steer", "queue")


@dataclass(frozen=True)
class InboxItem:
    """One pending or delivered user input in a built-in agent session."""

    #: Session-unique monotonic sequence (starting at 1) used for recall
    #: order and event correlation; never logged with the text.
    id: int
    #: Non-empty user input body (never written to logs). What the user
    #: typed: shown in the transcript, the pending preview and the recall.
    text: str
    #: Which channel the input was submitted on.
    delivery: Delivery
    #: What the model receives when it differs from ``text``: an explicit
    #: ``/{skill-name}`` command keeps the command in ``text`` and carries
    #: the command plus the loaded skill body here.
    task_text: str | None = None

    def model_text(self) -> str:
        """The input as the model receives it."""
        return self.text if self.task_text is None else self.task_text


class SessionInbox:
    """Steer / queue channels for one built-in agent session."""

    def __init__(self) -> None:
        self._steers: deque[InboxItem] = deque()
        self._queues: deque[InboxItem] = deque()
        self._steer_ready: asyncio.Event | None = None
        self._seq_lock = threading.Lock()
        self._next_id = 1

    def allocate_seq(self) -> int:
        """Allocate one monotonic sequence number (thread-safe).

        Shared with :class:`~snow_agent.core.agent_background.BackgroundCommandManager`
        so queued user inputs and background completion notifications stay in
        exact arrival order at the idle boundary.
        """
        with self._seq_lock:
            seq = self._next_id
            self._next_id += 1
            return seq

    # ---- submission -------------------------------------------------------------

    def enqueue(
        self, text: str, delivery: Delivery = "queue", *, task_text: str | None = None
    ) -> InboxItem:
        """Validate and append one input; returns the immutable item.

        ``task_text`` overrides what the model receives (see
        :class:`InboxItem`); it must be non-empty when given.
        """
        if not isinstance(text, str) or not text.strip():
            raise ValueError("inbox item text must be a non-empty string")
        if delivery not in _DELIVERIES:
            raise ValueError(f"unknown delivery {delivery!r}; expected 'steer' or 'queue'")
        if task_text is not None and (not isinstance(task_text, str) or not task_text.strip()):
            raise ValueError("inbox item task_text must be a non-empty string when given")
        item = InboxItem(id=self.allocate_seq(), text=text, delivery=delivery, task_text=task_text)
        if delivery == "steer":
            self._append_steer(item)
        else:
            self._queues.append(item)
        return item

    def _append_steer(self, item: InboxItem) -> None:
        self._steers.append(item)
        if self._steer_ready is not None:
            self._steer_ready.set()

    async def wait_for_steer(self) -> None:
        """Wake the turn's model request when a correction is pending."""
        ready = self._steer_ready = asyncio.Event()
        try:
            while not self._steers:
                await ready.wait()
                ready.clear()
        finally:
            self._steer_ready = None

    # ---- state queries ------------------------------------------------------------

    @property
    def pending_steers(self) -> tuple[InboxItem, ...]:
        """All pending steer items, first-consumed first."""
        return tuple(self._steers)

    @property
    def pending_queues(self) -> tuple[InboxItem, ...]:
        """All pending queue items, first-delivered first."""
        return tuple(self._queues)

    @property
    def pending_items(self) -> tuple[InboxItem, ...]:
        """All pending items in consumption priority order (steer, queue)."""
        return tuple(self._steers) + tuple(self._queues)

    @property
    def has_steers(self) -> bool:
        return bool(self._steers)

    @property
    def has_queues(self) -> bool:
        return bool(self._queues)

    @property
    def has_pending(self) -> bool:
        return bool(self._steers or self._queues)

    def __len__(self) -> int:
        return len(self._steers) + len(self._queues)

    def __bool__(self) -> bool:
        return self.has_pending

    # ---- consumption ------------------------------------------------------------

    def drain_steers(self) -> tuple[InboxItem, ...]:
        """Atomically clear and return every pending steer (never the queues).

        Called only by the agent loop at a safe step boundary; a later call
        without new submissions returns ``()``.
        """
        items = tuple(self._steers)
        self._steers.clear()
        return items

    def pop_next_turn(self) -> InboxItem | None:
        """The next input to start a turn with: earliest steer, else queue."""
        if self._steers:
            return self._steers.popleft()
        if self._queues:
            return self._queues.popleft()
        return None

    def recall_latest(self) -> InboxItem | None:
        """Pop the most recently submitted pending item (either channel)."""
        if self._steers and (not self._queues or self._steers[-1].id > self._queues[-1].id):
            return self._steers.pop()
        if self._queues:
            return self._queues.pop()
        return None

    def promote_oldest_queue(self) -> InboxItem | None:
        """Move the earliest queue item to the steer channel, keeping id/text."""
        if not self._queues:
            return None
        item = self._queues.popleft()
        promoted = replace(item, delivery="steer")
        self._append_steer(promoted)
        return promoted

    def promote_to_steer(self, item_id: int) -> InboxItem | None:
        """Move the queue item with ``item_id`` to the steer channel."""
        for index, item in enumerate(self._queues):
            if item.id == item_id:
                del self._queues[index]
                promoted = replace(item, delivery="steer")
                self._append_steer(promoted)
                return promoted
        return None

    def clear(self) -> tuple[InboxItem, ...]:
        """Drop every pending item and return them (explicit clears only)."""
        items = self.pending_items
        self._steers.clear()
        self._queues.clear()
        return items
