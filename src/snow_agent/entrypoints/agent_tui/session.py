"""Chat session and steer / queue turn lifecycle, driven by the host event loop."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, Protocol

from ...core.agent_inbox import Delivery, InboxItem, SessionInbox
from ...core.agent_loop import (
    ContextUsageSnapshot,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from ...core.agent_models import ModelEntry, ThinkingChoice, read_api_key
from ...core.errors import SnowError
from ...core.logutil import log_event


class TurnPresentation(Protocol):
    """The transcript operations needed to present one active turn."""

    def begin_turn(self, text: str) -> None: ...
    async def show_event(self, event: TurnEvent) -> None: ...
    def finish_turn(self) -> None: ...


def _call_factory(
    factory: Callable[..., Any],
    entry: Any,
    tools: Any,
    thinking: Any,
    initial_history: tuple[Any, ...] = (),
) -> Any:
    """Invoke the injected session factory, passing history only when there is some.

    Factories injected before persistence existed keep their
    ``(entry, tools, thinking)`` shape; only restored sessions carry a
    persisted conversation history.
    """
    if initial_history:
        return factory(entry, tools, thinking, initial_history=initial_history)
    return factory(entry, tools, thinking)


class ChatSession:
    """Own model selection, model history, and which turn can modify them."""

    def __init__(
        self,
        entry: ModelEntry,
        tools: Any,
        thinking: ThinkingChoice | None,
        session_factory: Callable[..., Any],
        *,
        presentation: TurnPresentation,
        start_worker: Callable[[Coroutine[Any, Any, None]], object],
        defer: Callable[[Callable[[], None]], object],
        changed: Callable[[], None],
        exit_chat: Callable[[], None],
        persistence: Any = None,
        initial_history: tuple[Any, ...] = (),
    ) -> None:
        self.entry = entry
        self.thinking = thinking
        self._tools = tools
        self._session_factory = session_factory
        self._persistence = persistence
        self._inbox = SessionInbox()
        self.session = _call_factory(session_factory, entry, tools, thinking, initial_history)
        self._bind_inbox()
        self._presentation = presentation
        self._start_worker = start_worker
        self._defer = defer
        self._changed = changed
        self._exit_chat = exit_chat

        self._active: object | None = None
        self._settled: object | None = None
        self._inbox_paused = False
        self.stopping = False
        self.first_token_seen = False
        self.last_outcome = ""
        self._tools_running: dict[str, str] = {}
        self._exit_pending = False
        #: Latest usage / context snapshot (events or the live session);
        #: ``None`` for sessions predating usage tracking.
        self.usage_snapshot: ContextUsageSnapshot | None = None

    @property
    def turn_running(self) -> bool:
        return self._active is not None

    @property
    def inbox(self) -> SessionInbox:
        """The shared steer / queue inbox feeding the active session."""
        return self._inbox

    @property
    def pending_items(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_items

    @property
    def pending_steers(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_steers

    @property
    def pending_queues(self) -> tuple[InboxItem, ...]:
        return self._inbox.pending_queues

    @property
    def has_pending_inbox(self) -> bool:
        return self._inbox.has_pending

    @property
    def inbox_paused(self) -> bool:
        """Whether the idle boundary holds deliveries after a stop or failure."""
        return self._inbox_paused

    # Back-compat aliases: the pre-steer FIFO queue surface. ``queued_messages``
    # lists every pending item's text (steers first), ``queue_paused`` is the
    # same pause flag under its old name.
    @property
    def queued_messages(self) -> tuple[str, ...]:
        return tuple(item.text for item in self._inbox.pending_items)

    @property
    def queue_paused(self) -> bool:
        return self._inbox_paused

    @queue_paused.setter
    def queue_paused(self, value: bool) -> None:
        self._inbox_paused = bool(value)

    @property
    def current_tool(self) -> str | None:
        return next(iter(self._tools_running.values()), None)

    def clear_outcome(self) -> None:
        self.last_outcome = ""

    def _bind_inbox(self) -> None:
        """Share the inbox with a rebuilt loop session (best effort)."""
        bind = getattr(self.session, "bind_inbox", None)
        if callable(bind):
            bind(self._inbox)

    def submit(
        self,
        text: str,
        *,
        delivery: Delivery = "queue",
        resume_if_paused: bool = True,
    ) -> InboxItem | None:
        """Enqueue one input; starts the next turn from the idle boundary.

        Steer items submitted while a turn runs are injected by the loop at
        its next safe step boundary; queue items stay pending until the turn
        ends. An idle (non-running) submission clears the pause flag and
        starts immediately unless ``resume_if_paused`` is False, so callers
        can keep a paused inbox paused while the user reorganizes it.
        """
        if self._exit_pending:
            return None
        item = self._inbox.enqueue(text, delivery)
        log_event(
            "agent_inbox_enqueued",
            delivery=item.delivery,
            pending_steers=len(self._inbox.pending_steers),
            pending_queues=len(self._inbox.pending_queues),
        )
        if not self.turn_running and resume_if_paused:
            self._inbox_paused = False
        self._start_next()
        return item

    def submit_steer(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        """Submit on the steer channel (mid-turn correction or next turn)."""
        return self.submit(text, delivery="steer", resume_if_paused=resume_if_paused)

    def submit_queue(self, text: str, *, resume_if_paused: bool = True) -> InboxItem | None:
        """Submit on the queue channel (delivered after the current turn)."""
        return self.submit(text, delivery="queue", resume_if_paused=resume_if_paused)

    def promote_queued(self) -> InboxItem | None:
        """Promote the earliest queued item to the steer channel."""
        item = self._inbox.promote_oldest_queue()
        if item is not None:
            log_event(
                "agent_inbox_promoted",
                pending_steers=len(self._inbox.pending_steers),
                pending_queues=len(self._inbox.pending_queues),
            )
            self._changed()
        return item

    def resume(self) -> None:
        if self._inbox_paused and self._inbox and not self.turn_running:
            self._inbox_paused = False
            self._start_next()

    def recall_pending(self) -> InboxItem | None:
        """Pop the most recently submitted pending item back for editing."""
        item = self._inbox.recall_latest()
        if item is not None:
            if not self._inbox and not self.turn_running:
                self._inbox_paused = False
            log_event(
                "agent_inbox_recalled",
                pending_steers=len(self._inbox.pending_steers),
                pending_queues=len(self._inbox.pending_queues),
            )
            self._changed()
        return item

    def recall_queued(self) -> str | None:
        """Back-compat wrapper returning only the recalled text."""
        item = self.recall_pending()
        return item.text if item is not None else None

    def request_stop(self) -> None:
        if not self.turn_running or self.stopping:
            return
        self.stopping = True
        self._inbox_paused = True
        try:
            self.session.cancel()
        except Exception:  # noqa: BLE001 - cancel must never break the TUI
            pass
        self._changed()

    def request_exit(self, *, immediate: bool = False) -> None:
        self._exit_pending = True
        if self.turn_running:
            self.request_stop()
        if immediate or not self.turn_running:
            self._settled = None
            self._exit_chat()

    def shutdown(self) -> None:
        """Invalidate any posted continuation before the UI is removed."""
        self._exit_pending = True
        self._settled = None
        self._active = None
        if self._persistence is not None:
            self._persistence.close()

    def clear_context(self) -> None:
        self.start_new_session()

    def start_new_session(self) -> None:
        """Replace the conversation with a fresh unsaved session (/new, /clear).

        The persistence controller releases the old session's lock first and
        records a fresh unsaved session id; whatever was already stored stays
        on disk untouched.
        """
        if self._persistence is not None:
            self._persistence.switch_to_new()
        self.session = _call_factory(
            self._session_factory, self.entry, self._tools, self.thinking
        )
        self._bind_inbox()
        self._inbox_paused = False
        self.usage_snapshot = None

    def load_resumed_session(
        self, entry: ModelEntry, thinking: ThinkingChoice | None, history: tuple[Any, ...]
    ) -> None:
        """Adopt a resumed session: rebuild the loop with the loaded history."""
        self.session = _call_factory(
            self._session_factory, entry, self._tools, thinking, tuple(history)
        )
        self._bind_inbox()
        self.entry = entry
        self.thinking = thinking
        self._inbox_paused = False
        self.usage_snapshot = None

    def switch_model(self, entry: ModelEntry, thinking: ThinkingChoice | None) -> bool:
        if entry.id == self.entry.id and thinking == self.thinking:
            return False
        switch = getattr(self.session, "switch_model", None)
        if callable(switch):
            switch(entry, thinking=thinking)
        else:
            self.session = _call_factory(self._session_factory, entry, self._tools, thinking)
            self._bind_inbox()
        self.entry = entry
        self.thinking = thinking
        if self._persistence is not None:
            try:
                self._persistence.sync_model(entry, thinking)
            except SnowError as err:
                self._post_error_line(
                    f"session model sync failed [{err.code}]: {err.message}", err
                )
        self._refresh_usage_snapshot()
        return True

    def _refresh_usage_snapshot(self) -> None:
        """Adopt the live session's snapshot (fresh ratio after a model swap)."""
        snapshot = getattr(self.session, "usage_snapshot", None)
        if snapshot is not None:
            self.usage_snapshot = snapshot

    def _start_next(self) -> None:
        if (
            self._exit_pending
            or self.turn_running
            or self._settled is not None
            or self._inbox_paused
            or not self._inbox
        ):
            self._changed()
            return
        item = self._inbox.pop_next_turn()
        if item is None:
            self._changed()
            return
        ticket = self._active = object()
        self.first_token_seen = False
        self.clear_outcome()
        self._presentation.begin_turn(item.text)
        self._changed()
        self._start_worker(self._run_turn(ticket, item.text))

    async def _run_turn(self, ticket: object, text: str) -> None:
        if self._active is not ticket:
            return
        model = self.entry.id
        log_event("agent_turn_start", model=model)
        try:
            if self.stopping:
                await self._present(TurnCancelled(()), model)
                return
            try:
                api_key = read_api_key(self.entry)
            except SnowError as err:
                await self._present(
                    TurnFailed(err.code, err.message, tuple(err.next_steps or ()), ()),
                    model,
                    # A pending inbox must not ride a key failure into an
                    # auto-retry loop; without one, keep the old no-pause
                    # behaviour so an empty idle state stays explorable.
                    pause_on_error=bool(self._inbox),
                )
                return
            try:
                async for event in self.session.run_turn(text, api_key):
                    if self._active is not ticket:
                        return
                    if isinstance(event, TurnFinished):
                        # Persist the finished turn before presenting it; a
                        # failed save surfaces as an error line, never silent.
                        self._persist_finished_turn(text, event)
                    await self._present(event, model)
            except Exception:  # noqa: BLE001 - the TUI must survive a broken turn
                if self._active is ticket:
                    await self._present(
                        TurnFailed(
                            "model_request_failed",
                            "The turn failed unexpectedly.",
                            ("Retry the task; if it persists, switch models.",),
                            (),
                        ),
                        model,
                    )
        finally:
            if self._active is ticket:
                self._finish(ticket)

    def _persist_finished_turn(self, text: str, event: TurnFinished) -> None:
        """Commit one finished turn to the session store (never silently)."""
        persistence = self._persistence
        if persistence is None:
            return
        try:
            persistence.commit_finished_turn(
                self.session,
                user_text=text,
                reply=event.reply,
                files=event.files,
                entry=self.entry,
                thinking=self.thinking,
            )
        except SnowError as err:
            self._post_error_line(
                f"session persist failed [{err.code}]: {err.message}", err
            )
        except Exception:  # noqa: BLE001 - a broken save must not kill the TUI
            self._post_error_line(
                "session persist failed: the finished turn could not be saved.",
                None,
            )

    def _post_error_line(self, text: str, err: SnowError | None) -> None:
        """Post an error line through the presentation when it supports it."""
        post = getattr(self._presentation, "post_line", None)
        if not callable(post):
            return
        steps = " ".join(err.next_steps or ()) if err is not None else ""
        message = f"{text}  next: {steps}" if steps else text
        post(message, "error")

    async def _present(
        self,
        event: TurnEvent,
        model: str,
        *,
        pause_on_error: bool = True,
    ) -> None:
        outcome = None
        if isinstance(event, (ThinkingDelta, TextDelta)):
            if not self.first_token_seen:
                self.first_token_seen = True
                self._changed()
        elif isinstance(event, UsageUpdated):
            self.usage_snapshot = event.snapshot
            self._changed()
        elif isinstance(event, ToolCallStarted):
            self._tools_running[event.call_id] = event.name
            self._changed()
        elif isinstance(event, ToolCallFinished):
            self._tools_running.pop(event.call_id, None)
            self._changed()
        elif isinstance(event, SteerInjected):
            # The steers left the inbox at the loop's safe boundary: refresh
            # the pending preview and let the transcript print the block.
            log_event("agent_steer_injected", model=model, count=len(event.items))
            self._changed()
        elif isinstance(event, TurnFinished):
            outcome = "finished"
            self.clear_outcome()
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        elif isinstance(event, TurnFailed):
            outcome = self.last_outcome = "failed"
            self._inbox_paused |= pause_on_error
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        elif isinstance(event, TurnCancelled):
            outcome = self.last_outcome = "cancelled"
            terminal_usage = getattr(event, "usage", None)
            if terminal_usage is not None:
                self.usage_snapshot = terminal_usage
        await self._presentation.show_event(event)
        if isinstance(event, TurnFailed):
            log_event(
                "agent_turn_end",
                model=model,
                outcome=outcome,
                code=event.code,
                rolled_back_steers=len(event.rolled_back_steers) or None,
            )
        elif isinstance(event, TurnCancelled):
            log_event(
                "agent_turn_end",
                model=model,
                outcome=outcome,
                rolled_back_steers=len(event.rolled_back_steers) or None,
            )
        elif outcome is not None:
            log_event("agent_turn_end", model=model, outcome=outcome)

    def _finish(self, ticket: object) -> None:
        try:
            self._presentation.finish_turn()
        finally:
            self._active = None
            self._settled = ticket
            self.stopping = False
            self._tools_running.clear()
            self._changed()
            # Only the continuation for this worker releases the FIFO. If a
            # keypress arrives first, submit() appends behind existing drafts.
            self._defer(lambda: self._after_turn(ticket))

    def _after_turn(self, ticket: object) -> None:
        if self._settled is not ticket:
            return
        self._settled = None
        if self._exit_pending:
            self._exit_chat()
        else:
            self._start_next()
