"""Agent turn loop for the built-in agent.

Drives one user turn against a selected model: streams the model response
through a :class:`~snow_agent.core.model_adapter.ModelAdapter`, executes the
tools the model calls (the workspace file tools and the WebFetch / WebSearch
web tools; each call runs on a worker thread so a slow fetch cannot freeze
the UI), pairs every tool call id with exactly one
result and keeps requesting the model until it produces a final answer.
The TUI and ``agent run`` consume the same :class:`AgentSession` turn events.

Guarantees:

- Only complete tool calls are executed; prose and code blocks are never
  treated as calls, and calls whose argument JSON did not parse are paired
  with an ``invalid_params`` error result instead of being executed.
- Model reasoning deltas are re-emitted as display-only ``ThinkingDelta``
  events: they never enter the reply text, the conversation history or logs.
- Tool failures are returned to the model as result envelopes so it can
  correct course within the same turn. A tool call that raises unexpectedly
  ends the turn as ``tool_execution_failed`` with the conversation restored.
- No per-turn model request or time limit: a turn runs until the model
  produces a final answer, the user cancels or an error occurs. A response
  has no total time limit either: the transports report
  ``model_request_timeout`` only when the provider sends nothing for the
  stall timeout. Each tool result is bounded by ``max_tool_result_bytes``
  (oversized payloads are truncated with a ``truncated`` marker).
- A failed or cancelled turn leaves no history trace: the conversation is
  restored to its pre-turn snapshot, so the next turn starts clean and an
  executed Write is never replayed. The files the turn created or modified
  (:class:`~snow_agent.core.agent_tools.FileChange` entries) are reported
  with the terminal event.
- Mid-turn steer messages (``delivery="steer"`` items of the session's
  :class:`~snow_agent.core.agent_inbox.SessionInbox`) can replace an unfinished
  model response, including while it is streaming text. Otherwise they join
  the history after a fully paired tool batch or a complete tool-free response.
  ``SteerInjected`` announces the injection. Queue items wait for a new turn.
  An item carries the text the model receives (``InboxItem.model_text``),
  which differs from what the user typed for an explicit ``/{skill-name}``
  command. Steers injected into a turn that later cancels or fails roll
  back with the turn and are listed on the terminal event's
  ``rolled_back_steers``.
- Cancellation is requested via :meth:`AgentSession.cancel` (an asyncio
  event set from the caller's context); the loop stops between stream
  chunks, during each tool execution and between batches, cancelling the
  pending stream-read task before closing the model stream instead of
  draining it. When cancellation wins while a tool is running (a long Bash
  command, a web fetch or search in flight), the tool set is interrupted so
  the command and its process group terminate and the network call is cut
  off, the running call is awaited to its bounded return and
  the turn ends cancelled without a ``ToolCallFinished`` for that call.
  Every exit path that can leave a tool running (cancel, ``GeneratorExit``,
  ``asyncio.CancelledError``, an unexpected exception) interrupts the tool
  set first, so nothing started by the turn outlives it.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .agent_background import (
    BackgroundCommandInfo,
    BackgroundDelivery,
    find_orphaned_background_commands,
    format_background_notification,
    format_orphaned_background_notice,
)
from .agent_capability_tools import AgentTools
from .agent_events import (
    BackgroundNotificationDelivered,
    ModelRecoveryWait,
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
from .agent_inbox import InboxItem, SessionInbox
from .agent_models import ModelEntry, ThinkingChoice, read_api_key
from .agent_plan import AUTO, MODES, PLAN, PLAN_MODE_DIRECTIVE, mode_of
from .agent_recovery import PendingRequest, SaveRecovery, schedule_retry, wait_for_retry
from .agent_session_codec import new_session_id
from .agent_subagent_roles import SubagentRoles, plan_roles
from .agent_subagents import (
    SUBAGENT_CANCELLED,
    SubagentOutcome,
    SubagentRuns,
    SubagentTree,
    parse_subagent_args,
    resolve_subagent_model,
)
from .agent_tool_results import bounded_tool_result
from .agent_tools import FileChange, WorkspaceTools
from .agent_usage import ContextUsageSnapshot, SessionUsageTracker, resolve_context_window
from .errors import SnowError
from .model_adapter import (
    AssistantDone,
    ModelAdapter,
    NeutralMessage,
    StreamDone,
    TextPart,
    ToolCallInvalid,
    build_adapter,
    neutral_tool_results,
    neutral_user_message,
    normalize_neutral_message,
)
from .model_adapter import TextDelta as AdapterTextDelta
from .model_adapter import ThinkingDelta as AdapterThinkingDelta
from .model_adapter import ToolCall as AdapterToolCall
from .model_transport import ModelLimitError

#: Module-level sentinel returned instead of an adapter event on cancel;
#: compared by identity only.
_CANCELLED = object()
_STEER_REQUESTED = object()
#: Returned by :meth:`AgentSession._run_tool_interruptibly` when cancellation
#: won while the tool was running; the result of that call is discarded.
_CANCELLED_MID_TOOL = object()


@dataclass
class LoopLimits:
    """Per-turn budget for the agent loop (a turn has no request or time limit)."""

    #: Max serialized bytes of one tool result envelope; paged tools except.
    max_tool_result_bytes: int = 64 * 1024


async def _aclose_quietly(iterator: Any) -> None:
    """Close an underlying async iterator without raising."""
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - teardown must not mask the real outcome
        pass


class AgentSession:
    """One conversation with one or more model entries over the agent tools.

    The session owns the protocol-neutral conversation history, the active
    protocol adapter, the turn guard and the cancellation flag. ``primer`` is
    optional session-start context (the workspace and skill summaries) that
    seeds the history once and rides along every request. Switching models
    (:meth:`switch_model`) swaps the active adapter and thinking intensity
    while preserving the neutral history. Turns are sequential: a second
    ``run_turn`` while one is running raises ``turn_in_progress``.
    """

    supports_model_recovery = True

    def __init__(
        self,
        entry: ModelEntry,
        tools: WorkspaceTools | AgentTools,
        *,
        limits: LoopLimits | None = None,
        thinking: ThinkingChoice | None = None,
        primer: str | None = None,
        initial_history: Sequence[NeutralMessage] = (),
        inbox: SessionInbox | None = None,
        system_prompt: str | None = None,
        subagent_roles: SubagentRoles | None = None,
        subagent_tree: SubagentTree | None = None,
        depth: int = 0,
        session_id: str | None = None,
    ) -> None:
        self._entry = entry
        self._tools = tools
        self._limits = limits if limits is not None else LoopLimits()
        self._inbox = inbox if inbox is not None else SessionInbox()
        self._background = getattr(tools, "background", None)
        if self._background is not None:
            bind_seq = getattr(self._background, "bind_seq_provider", None)
            if callable(bind_seq):
                bind_seq(self._inbox.allocate_seq)
        # Stable per-conversation id for gateways that route by one (OpenCode);
        # resumed sessions reuse the persisted id, others mint a fresh one.
        self._session_id = session_id or new_session_id()
        self._adapter: ModelAdapter = build_adapter(entry, self._session_id)
        self._roles = subagent_roles
        self._subagents: SubagentRuns | None = None
        self._subagent_tree = subagent_tree
        self._depth = depth
        if self._depth == 0 and isinstance(tools, AgentTools) and tools.allows("Subagent"):
            self._roles = self._roles or tools.load_subagent_roles()
            self._subagents = SubagentRuns(tools.background)
            self._subagent_tree = self._subagent_tree or SubagentTree()
        # The primer (workspace and skill summaries) seeds the history so every
        # request carries it; failed-turn restores keep it because snapshots
        # are taken after seeding. Restored sessions additionally replay their
        # persisted conversation history after the primer; the primer itself is
        # never persisted (it is rebuilt fresh on every start / resume).
        normalized_initial: list[NeutralMessage] = []
        for item in initial_history:
            normalized_initial.extend(normalize_neutral_message(item))
        self._orphaned_background = find_orphaned_background_commands(normalized_initial)
        effective_primer = primer
        if self._orphaned_background:
            orphan_notice = format_orphaned_background_notice(self._orphaned_background)
            effective_primer = (
                f"{primer}\n\n{orphan_notice}" if primer else orphan_notice
            )
        self._system_prompt = system_prompt
        self._base_primer = effective_primer
        self._history: list[NeutralMessage] = []
        self._primer_count = 0
        self._write_primer()
        self._history.extend(normalized_initial)
        self._cancel_event = asyncio.Event()
        self._running = False
        self._thinking = thinking
        window, window_source = resolve_context_window(entry)
        self._usage_tracker = SessionUsageTracker(
            context_window=window, context_window_source=window_source
        )

    @property
    def entry(self) -> ModelEntry:
        """The active model entry for this session."""
        return self._entry

    @property
    def adapter(self) -> ModelAdapter:
        """The protocol adapter built for this session's active model entry."""
        return self._adapter

    @property
    def thinking(self) -> ThinkingChoice | None:
        """The thinking intensity selected for this session's requests."""
        return self._thinking

    @property
    def inbox(self) -> SessionInbox:
        """The steer / queue inbox this session drains at safe step boundaries."""
        return self._inbox

    @property
    def background(self) -> Any:
        """The background manager attached to this session's tools, if any."""
        return self._background

    @property
    def orphaned_background(self) -> tuple[tuple[str, str], ...]:
        """Background command ids from a resumed history that no longer exist."""
        return self._orphaned_background

    def terminate_all_background(self, *, reset: bool = False) -> tuple[BackgroundCommandInfo, ...]:
        """Terminate all running background Bash commands owned by this session."""
        if self._background is None:
            return ()
        return self._background.terminate_all(reset=reset)

    @property
    def usage_snapshot(self) -> ContextUsageSnapshot:
        """The current token usage / context occupancy snapshot."""
        return self._usage_tracker.snapshot()

    def needs_compaction(self, threshold: float = 0.8) -> bool:
        """Whether the context window occupancy reached ``threshold``.

        The single compaction signal for any future automatic history
        compaction; ``False`` when the window or occupancy is unknown.
        """
        ratio = self._usage_tracker.snapshot().context_ratio
        return ratio is not None and ratio >= threshold

    def bind_inbox(self, inbox: SessionInbox) -> None:
        """Share one inbox between the UI layer and this session.

        Raises :class:`SnowError` (``turn_in_progress``) while a turn is
        running; rebinding between turns keeps the session and the UI on the
        same pending items.
        """
        if self._running:
            raise SnowError(
                "turn_in_progress",
                "Cannot bind an inbox while a turn is running in this session.",
                next_steps=(
                    "Wait for the current turn to finish or cancel it"
                    " before binding an inbox.",
                ),
            )
        self._inbox = inbox
        if self._background is not None:
            bind_seq = getattr(self._background, "bind_seq_provider", None)
            if callable(bind_seq):
                bind_seq(inbox.allocate_seq)

    @property
    def history(self) -> tuple[NeutralMessage, ...]:
        """The protocol-neutral conversation history accumulated so far."""
        return tuple(self._history)

    @property
    def history_len(self) -> int:
        """Number of neutral messages currently in the history."""
        return len(self._history)

    @property
    def primer_count(self) -> int:
        """How many history-head messages are the session primer (0 or 1)."""
        return self._primer_count

    @property
    def conversation_history(self) -> tuple[NeutralMessage, ...]:
        """The persistable conversation history: everything but the primer.

        Failed or cancelled turns restore this view to its pre-turn snapshot
        together with the full history, so a finished turn's delta is always
        ``conversation_history[<persisted count>:]``.
        """
        return tuple(self._history[self._primer_count :])

    def switch_model(
        self,
        entry: ModelEntry,
        *,
        thinking: ThinkingChoice | None = None,
    ) -> None:
        """Switch the active model entry and thinking intensity, keeping history.

        Raises :class:`SnowError` (``turn_in_progress``) if called while a
        turn is running, or ``model_protocol_unsupported`` if ``entry`` uses
        an unsupported protocol (leaving the current model untouched).
        """
        if self._running:
            raise SnowError(
                "turn_in_progress",
                "Cannot switch models while a turn is running in this session.",
                next_steps=(
                    "Wait for the current turn to finish or cancel it"
                    " before switching models.",
                ),
            )
        adapter = build_adapter(entry, self._session_id)
        self._entry = entry
        self._adapter = adapter
        self._thinking = thinking
        window, window_source = resolve_context_window(entry)
        self._usage_tracker.configure_context_window(window, window_source)

    @property
    def mode(self) -> str:
        """The session mode in effect: ``auto`` or ``plan``."""
        return mode_of(self._tools)

    def set_mode(self, mode: str, *, during_turn: bool = False) -> None:
        """Switch between ``auto`` (the full tool set) and ``plan`` (read-only).

        Plan mode also reaches the primer and the subagent roles. Raises
        ``turn_in_progress`` while a turn runs, unless ``during_turn`` is set
        for the SubmitPlan handoff, which leaves Plan mode from inside the
        turn that waited for the user.
        """
        if mode not in MODES:
            raise SnowError("invalid_arguments", f"Unknown session mode {mode!r}.")
        if self._running and not during_turn:
            raise SnowError(
                "turn_in_progress",
                "Cannot switch modes while a turn is running in this session.",
                next_steps=(
                    "Wait for the current turn to finish or cancel it before switching modes.",
                ),
            )
        set_mode = getattr(self._tools, "set_mode", None)
        if callable(set_mode):
            set_mode(mode)
        self._write_primer()

    def cancel(self) -> None:
        """Request cancellation of this turn and every active descendant.

        The next turn starts with a fresh flag. Existing descendants stop
        even when there is no parent turn in progress.
        """
        self._cancel_event.set()
        if self._subagents is not None:
            self._subagents.cancel()

    @property
    def has_running_subagents(self) -> bool:
        return self._subagents is not None and self._subagents.has_running

    async def close_subagents(self) -> None:
        """Cancel children and discard their outcomes on session disposal."""
        if self._subagents is not None:
            self._subagents.cancel(closing=True)
            await self._subagents.wait()

    async def _settle_subagents(self) -> None:
        if self._subagents is not None:
            self._subagents.cancel()
            await self._subagents.wait()

    def _schemas(self) -> list[dict]:
        schemas = self._tools.schemas()
        roles = self._visible_roles()
        if self._subagents is not None and roles is not None:
            schemas.append(roles.schema())
        return schemas

    def _visible_roles(self) -> SubagentRoles | None:
        """The roles the current mode offers: Plan mode keeps read-only work only."""
        if self._roles is None or mode_of(self._tools) == AUTO:
            return self._roles
        return plan_roles(self._roles)

    async def _call_subagent(self, arguments: dict[str, Any], api_key: str) -> dict[str, Any]:
        runs, tree, tools = self._subagents, self._subagent_tree, self._tools
        roles = self._visible_roles()
        assert runs is not None and tree is not None and roles is not None
        assert isinstance(tools, AgentTools)
        try:
            if self._cancel_event.is_set():
                raise SnowError("turn_cancelled", "The parent turn was cancelled.")
            role_id, task, background = parse_subagent_args(arguments)
            role = roles.get(role_id)
            tree.check_capacity(self._depth)
            entry, thinking = resolve_subagent_model(
                role, self.entry, self.thinking, tools.model_config_path
            )
            key = api_key if role.model == "default" else read_api_key(entry)
            child_tools = tools.for_subagent(role.tools)
            child = AgentSession(
                entry,
                child_tools,
                limits=LoopLimits(self._limits.max_tool_result_bytes),
                thinking=thinking,
                primer=child_tools.primer(),
                system_prompt=role.system_prompt,
                depth=self._depth + 1,
            )
            return await runs.start(
                role_id,
                background=background,
                tree=tree,
                limit=self._limits.max_tool_result_bytes,
                drive=lambda: child._run_to_completion(task, key),
                cancel=child.cancel,
            )
        except SnowError as err:
            result = {"ok": False, "error": {"code": err.code, "message": err.message}}
            return bounded_tool_result(result, self._limits.max_tool_result_bytes)

    async def _run_to_completion(self, task: str, api_key: str) -> SubagentOutcome:
        """Run a private initial turn and settle all of its background continuations."""
        notifications: tuple[BackgroundDelivery, ...] = ()
        try:
            while True:
                terminal: TurnFinished | TurnFailed | TurnCancelled | None = None
                async for event in self.run_turn(
                    task, api_key, initial_notifications=notifications
                ):
                    if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
                        terminal = event
                if isinstance(terminal, TurnFailed):
                    return SubagentOutcome("failed", error=(terminal.code, terminal.message))
                if isinstance(terminal, TurnCancelled):
                    return SUBAGENT_CANCELLED
                if not isinstance(terminal, TurnFinished):
                    raise SnowError("model_stream_interrupted", "The subagent turn did not finish.")
                delivery = None
                while self._background and not self._cancel_event.is_set():
                    delivery = self._background.pop_next_delivery()
                    if delivery is not None:
                        break
                    if not (
                        self._background.has_running or self._background.has_pending_deliveries
                    ):
                        break
                    await self._background.wait_for_change(cancel_event=self._cancel_event)
                if self._cancel_event.is_set():
                    return SUBAGENT_CANCELLED
                if delivery is None:
                    return SubagentOutcome("completed", reply=terminal.reply)
                task = format_background_notification(delivery)
                notifications = (delivery,)
        finally:
            await self.close_subagents()
            await asyncio.to_thread(self.terminate_all_background, reset=True)

    def _interrupt_tools(self) -> None:
        """Interrupt the tool set if it supports it (terminates a running Bash).

        Safe on every exit path: tool sets without ``interrupt`` and idle
        tool sets are both no-ops.
        """
        interrupt = getattr(self._tools, "interrupt", None)
        if callable(interrupt):
            interrupt()

    async def run_turn(
        self,
        user_text: str,
        api_key: str,
        *,
        initial_notifications: Sequence[BackgroundDelivery] = (),
        pending: PendingRequest | None = None,
        save_recovery: SaveRecovery | None = None,
        display_text: str | None = None,
        recovery_owner: str = "turn",
    ) -> AsyncIterator[TurnEvent]:
        """Run one user turn; yields turn events until a terminal event.

        Terminal events (:class:`TurnFinished`, :class:`TurnFailed`,
        :class:`TurnCancelled`) end the turn. Failed and cancelled turns
        restore the conversation snapshot taken before the turn and requeue
        any in-flight background notifications; cancelled turns also terminate
        background commands spawned during this turn (leaving earlier turns'
        background commands alive).
        """
        if self._running:
            raise SnowError(
                "turn_in_progress",
                "A turn is already running in this session.",
                next_steps=(
                    "Wait for the current turn to finish or cancel it,"
                    " then submit the task again.",
                ),
            )
        if pending is not None:
            self.set_mode(pending.mode)
        self._running = True
        snapshot = list(self._history)
        before_files = self._tools.changed_files()
        self._usage_tracker.begin_turn()
        # A fresh event per turn keeps the flag bound to the running loop
        # and drops stale cancellation requests from between turns.
        self._cancel_event = asyncio.Event()
        self._tool_task: asyncio.Task[Any] | None = None
        turn_token = object()
        self._set_tools_turn_token(turn_token)
        if self._background is not None and initial_notifications:
            self._background.claim_deliveries(turn_token, initial_notifications)
        # Steer messages injected at safe step boundaries in this turn; they
        # ride the single-turn atomic commit: any cancel / failure restores
        # the pre-turn snapshot and rolls them back with the turn.
        injected_steers: list[InboxItem] = []
        committed = False
        loop = asyncio.get_running_loop()
        recovery = pending.recovery if pending is not None else None
        earlier_files = pending.files if pending is not None else ()

        def files() -> tuple[FileChange, ...]:
            return (*earlier_files, *(
                item for item in self._turn_files(before_files) if item.path not in earlier_paths
            ))

        earlier_paths = {item.path for item in earlier_files}

        def save_boundary() -> None:
            if save_recovery is not None and recovery is not None:
                save_recovery(PendingRequest(
                    recovery, tuple(self._history[len(snapshot):]), files(),
                    display_text if display_text is not None else user_text,
                    self.mode, recovery_owner,
                ))

        try:
            if self._orphaned_background and pending is None:
                self._history.append(
                    neutral_user_message(
                        format_orphaned_background_notice(self._orphaned_background)
                    )
                )
            if pending is None:
                self._history.append(neutral_user_message(user_text))
            else:
                self._history.extend(pending.messages)
            retry_at = recovery.retry_at if recovery is not None else None
            report_retry = False
            while True:  # no request limit: until a final answer, cancel or error
                # ``forced``: a steer ended the recovery wait before its deadline.
                forced = False
                if retry_at is not None:
                    assert recovery is not None
                    due = report_retry or retry_at > time.time()
                    forced = due and self._inbox.has_steers
                    if due and not forced:
                        yield ModelRecoveryWait(recovery)
                        forced = await wait_for_retry(retry_at, self._cancel_event, self._inbox)
                        yield ModelRecoveryWait(None)
                    retry_at = None
                    report_retry = False
                if self._cancel_event.is_set():
                    yield await self._cancel_turn(
                        snapshot, before_files, injected_steers, turn_token
                    )
                    return
                if self._inbox.has_steers:
                    # Paired history: the steer joins the next request instead
                    # of waiting for a recovery deadline.
                    steers = self._drain_steers_at_safe_boundary(injected_steers)
                    if steers:
                        save_boundary()
                        yield SteerInjected(items=steers)
                stream = self._adapter.stream(
                    self._history, self._schemas(), api_key, thinking=self._thinking
                )
                anext_task: asyncio.Future[Any] | None = None
                cancel_task = loop.create_task(self._cancel_event.wait())
                steer_task = loop.create_task(self._inbox.wait_for_steer())
                text_parts: list[str] = []
                batch: list[AdapterToolCall | ToolCallInvalid] = []
                assistant_message: Any = None
                failure: SnowError | None = None
                redirected = False
                try:
                    while True:
                        event, anext_task = await self._next_adapter_event(
                            stream, anext_task, cancel_task,
                            steer_task if assistant_message is None else None,
                        )
                        if event is _CANCELLED:
                            yield await self._cancel_turn(
                                snapshot, before_files, injected_steers, turn_token
                            )
                            return
                        if event is _STEER_REQUESTED:
                            if self._inbox.has_steers:
                                redirected = True
                                break
                            steer_task = loop.create_task(self._inbox.wait_for_steer())
                            continue
                        if isinstance(event, AdapterTextDelta):
                            text_parts.append(event.text)
                            yield TextDelta(event.text)
                        elif isinstance(event, AdapterThinkingDelta):
                            # Display-only passthrough: reasoning never joins
                            # text_parts, so the reply stays thought-free.
                            yield ThinkingDelta(event.text)
                        elif isinstance(event, (AdapterToolCall, ToolCallInvalid)):
                            batch.append(event)
                        elif isinstance(event, AssistantDone):
                            assistant_message = event.message
                        elif isinstance(event, StreamDone):
                            # The request really happened: its reported usage
                            # joins the session totals even if the turn later
                            # fails or cancels (billing already occurred).
                            self._usage_tracker.record_request(event.usage)
                            continue
                except StopAsyncIteration:
                    pass  # stream complete; AssistantDone carries the message
                except SnowError as err:
                    failure = err
                except Exception:  # noqa: BLE001 - last-resort stream guard
                    failure = SnowError(
                        "model_request_failed",
                        "The model request failed unexpectedly.",
                        next_steps=("Retry the task; if it persists, switch models.",),
                    )
                finally:
                    await self._shutdown_request(stream, anext_task, cancel_task, steer_task)
                if redirected:
                    # The incomplete assistant response and any proposed calls
                    # are still local to this request. History is fully paired:
                    # the loop start joins the pending steer before the request.
                    continue
                if isinstance(failure, ModelLimitError) and assistant_message is None:
                    if recovery is not None and recovery.keeps_wait(forced, failure.signal):
                        retry_at, report_retry = recovery.retry_at, False
                        continue
                    recovery = schedule_retry(failure.signal, recovery)
                    if recovery.waiting:
                        save_boundary()
                        retry_at = recovery.retry_at
                        report_retry = True
                        continue
                    failure = recovery.error(pending=save_recovery is not None)
                if failure is not None and recovery is not None and save_recovery is not None:
                    # Preserve the paired request on an indefinite quota pause or
                    # a different provider failure during recovery.
                    recovery = replace(recovery, waiting=False)
                    save_boundary()
                    self._commit_background(turn_token)
                    self._restore_history(snapshot)
                    self._usage_tracker.rollback_turn()
                    yield TurnFailed(
                        failure.code, failure.message, failure.next_steps, files(),
                        usage=self._usage_tracker.snapshot(), recovery=recovery,
                    )
                    return
                if failure is not None:
                    yield self._fail_turn(
                        failure.code,
                        failure.message,
                        failure.next_steps,
                        snapshot,
                        before_files,
                        injected_steers,
                        turn_token,
                    )
                    return
                if assistant_message is None:
                    yield self._fail_turn(
                        "model_stream_interrupted",
                        f"The response stream of model {self._entry.id!r} ended"
                        " without a complete assistant message.",
                        ("Retry the task; if it persists, switch models.",),
                        snapshot,
                        before_files,
                        injected_steers,
                        turn_token,
                    )
                    return

                if recovery is not None:
                    recovery = replace(
                        recovery, retry_at=None, short_attempts=0, short_seconds=0,
                        deferred=(), waiting=True,
                    )
                self._history.extend(normalize_neutral_message(assistant_message))
                # The assistant message is part of the context now: report
                # the occupancy (provider-derived or estimated) for this
                # sub-request before the loop continues.
                self._usage_tracker.update_context(self._history)
                yield UsageUpdated(self._usage_tracker.snapshot())
                if not batch:
                    # Safe step boundary 2 (tool-free response): before the
                    # turn would finish, pending steers and background
                    # completions are injected and the loop continues.
                    if self._cancel_event.is_set():
                        yield await self._cancel_turn(
                            snapshot, before_files, injected_steers, turn_token
                        )
                        return
                    steers = self._drain_steers_at_safe_boundary(injected_steers)
                    bg_notifs = self._drain_background_at_safe_boundary(turn_token)
                    if steers or bg_notifs:
                        save_boundary()
                        if steers:
                            yield SteerInjected(items=steers)
                        if bg_notifs:
                            yield BackgroundNotificationDelivered(notifications=bg_notifs)
                        continue
                    self._commit_background(turn_token)
                    self._orphaned_background = ()
                    committed = True
                    yield TurnFinished(
                        "".join(text_parts),
                        files(),
                        usage=self._usage_tracker.finish_turn(),
                    )
                    return

                results: list[dict[str, Any]] = []
                try:
                    for call in batch:
                        if self._cancel_event.is_set():
                            break
                        if isinstance(call, AdapterToolCall):
                            yield ToolCallStarted(
                                call.name, call.call_id, arguments=call.arguments
                            )
                        else:
                            yield ToolCallStarted(
                                call.name, call.call_id, raw_args=call.raw_args
                            )
                        # Race tool execution against cancellation so a stop
                        # interrupts synchronous tools and child sessions.
                        started_at = time.monotonic()
                        bounded = await self._run_tool_interruptibly(call, api_key)
                        if bounded is _CANCELLED_MID_TOOL:
                            break
                        duration_ms = int((time.monotonic() - started_at) * 1000)
                        take_display = getattr(self._tools, "take_last_display", None)
                        display = take_display() if callable(take_display) else None
                        ok = bool(bounded.get("ok"))
                        error_code = None
                        if not ok:
                            error = bounded.get("error")
                            error_code = (
                                str(error.get("code"))
                                if isinstance(error, dict)
                                else "unknown"
                            )
                        yield ToolCallFinished(
                            call.name,
                            call.call_id,
                            ok,
                            error_code,
                            result=bounded,
                            duration_ms=duration_ms,
                            display=display,
                        )
                        results.append(bounded)
                except Exception:  # noqa: BLE001 - a broken tool round must
                    # not escape the loop and corrupt the session state
                    self._interrupt_tools()
                    yield self._fail_turn(
                        "tool_execution_failed",
                        "A tool call failed unexpectedly; the turn was"
                        " stopped and the conversation restored.",
                        ("Retry the task; if it persists, simplify it.",),
                        snapshot,
                        before_files,
                        injected_steers,
                        turn_token,
                    )
                    return
                if self._cancel_event.is_set():
                    # Cancelled between or during tool calls (the interrupted
                    # call's result was discarded): the snapshot restore keeps
                    # the protocol history free of half-paired tool calls.
                    yield await self._cancel_turn(
                        snapshot, before_files, injected_steers, turn_token
                    )
                    return
                self._history.extend(
                    neutral_tool_results(batch, results)
                )
                # Safe step boundary 1 (tool batch fully paired): pending
                # steers and background completions join the history before
                # the next model request.
                steers = self._drain_steers_at_safe_boundary(injected_steers)
                if steers:
                    yield SteerInjected(items=steers)
                bg_notifs = self._drain_background_at_safe_boundary(turn_token)
                if bg_notifs:
                    yield BackgroundNotificationDelivered(notifications=bg_notifs)
                save_boundary()
        except SnowError:
            self._restore_history(snapshot)
            self._usage_tracker.rollback_turn()
            raise
        except asyncio.CancelledError:
            self._interrupt_tools()
            yield await self._cancel_turn(
                snapshot, before_files, injected_steers, turn_token
            )
        except GeneratorExit:
            self._interrupt_tools()
            self._restore_history(snapshot)
            self._usage_tracker.rollback_turn()
            self._requeue_background(turn_token)
            self._terminate_turn_background(turn_token)
            await self._settle_subagents()
            raise
        finally:
            self._running = False
            self._set_tools_turn_token(None)
            if not committed:
                self._requeue_background(turn_token)
            # Last-resort guard for exit paths with no dedicated handler (an
            # injected KeyboardInterrupt, a stray exception in the middle of
            # an unwind): a tool call still in flight must not outlive the
            # turn, so interrupt it here on the way out.
            tool_task = self._tool_task
            if tool_task is not None and not tool_task.done():
                self._interrupt_tools()
            self._tool_task = None

    # ---- per-request consumption ---------------------------------------------------

    async def _next_adapter_event(
        self,
        stream: Any,
        anext_task: asyncio.Future[Any] | None,
        cancel_task: asyncio.Future[Any],
        steer_task: asyncio.Task[None] | None,
    ) -> tuple[Any, asyncio.Future[Any] | None]:
        """The next adapter event plus the pending stream-read task handle.

        Returns ``(event, anext_task)``: the event is the adapter event or
        a cancellation or steer sentinel, and ``anext_task`` is the unread
        ``stream.__anext__()`` task the caller must pass to
        ``_shutdown_request`` (or ``None`` when the task completed and its
        result is returned). Raises ``StopAsyncIteration`` when the stream is
        complete and ``SnowError`` (or any other exception) when the adapter
        fails. The wait has no deadline: a response takes as long as the
        provider keeps sending data, and a stall is the transport's to report.
        """
        loop = asyncio.get_running_loop()
        if self._cancel_event.is_set():
            return _CANCELLED, anext_task
        if anext_task is None and steer_task is not None and steer_task.done():
            return _STEER_REQUESTED, None
        if anext_task is None:
            anext_task = loop.create_task(stream.__anext__())
        waiters = {anext_task, cancel_task}
        if steer_task is not None:
            waiters.add(steer_task)
        done, _pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if cancel_task in done:
            return _CANCELLED, anext_task
        if anext_task in done:
            return anext_task.result(), None
        return _STEER_REQUESTED, anext_task

    async def _shutdown_request(
        self,
        stream: Any,
        anext_task: asyncio.Future[Any] | None,
        cancel_task: asyncio.Future[Any],
        steer_task: asyncio.Task[None],
    ) -> None:
        """Cancel pending request tasks and close the model stream.

        The pending ``stream.__anext__()`` task is cancelled and awaited
        before the stream is closed, so the adapter's ``finally`` blocks run
        first and ``aclose`` never hits a still-running generator.
        """
        tasks = [task for task in (anext_task, cancel_task, steer_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _aclose_quietly(stream)

    # ---- tool execution --------------------------------------------------------------

    async def _run_tool_interruptibly(
        self, call: AdapterToolCall | ToolCallInvalid, api_key: str
    ) -> Any:
        """Race one async or worker-thread tool call against the cancel event.

        Returns the bounded result envelope, or the ``_CANCELLED_MID_TOOL``
        sentinel when cancellation won while the call was executing: the tool
        set is interrupted (a running Bash command and its process group
        terminate), the running call is awaited to its own bounded return
        (Bash dies quickly; a tool without interrupt support finishes on its
        own) and its result is discarded, so the turn ends cancelled without
        a ``ToolCallFinished`` for this call. When the call finished before
        or with the cancel, its result is returned normally.
        """
        loop = asyncio.get_running_loop()
        if (
            isinstance(call, AdapterToolCall)
            and call.name == "Subagent"
            and self._subagents is not None
        ):
            tool_task = loop.create_task(self._call_subagent(call.arguments, api_key))
        else:
            tool_task = loop.create_task(asyncio.to_thread(self._run_tool, call))
        self._tool_task = tool_task
        cancel_task = loop.create_task(self._cancel_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {tool_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except BaseException:
            # The turn is unwinding while the tool may still run (cancel
            # injected into this await, generator close, loop shutdown):
            # interrupt the tool set and stop the cancel waiter before the
            # exception continues, so nothing started here outlives the turn.
            self._interrupt_tools()
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)
            raise
        cancel_task.cancel()
        await asyncio.gather(cancel_task, return_exceptions=True)
        if tool_task in done:
            self._tool_task = None
            return tool_task.result()
        self._interrupt_tools()
        if self._subagents is not None:
            self._subagents.cancel()
        await tool_task
        self._tool_task = None
        return _CANCELLED_MID_TOOL

    def _run_tool(self, call: AdapterToolCall | ToolCallInvalid) -> dict[str, Any]:
        """Execute one collected call; invalid arguments are never executed."""
        if isinstance(call, AdapterToolCall):
            result = self._tools.execute(call.name, call.arguments)
        else:
            result = {
                "ok": False,
                "error": {
                    "code": "invalid_params",
                    "message": "Tool arguments were not valid JSON;"
                    " resend the call with a JSON object.",
                },
            }
        return bounded_tool_result(result, self._limits.max_tool_result_bytes, tool=call.name)

    # ---- helpers -----------------------------------------------------------------

    def _restore_history(self, snapshot: list[NeutralMessage]) -> None:
        """Restore the in-place history to the pre-turn snapshot.

        The head keeps stating the tool set's current mode: a handoff may have
        left Plan mode inside the turn.
        """
        self._history[:] = snapshot
        self._write_primer()

    def _write_primer(self) -> None:
        """Lay the history head: the system prompt / primer plus the Plan directive.

        The head is session memory, so it states the mode the tool set is in
        right now; subagents carry no directive because their tool set is
        capped by the parent's mode instead.
        """
        primer = self._base_primer
        if self._depth == 0 and mode_of(self._tools) == PLAN:
            primer = f"{primer}\n\n{PLAN_MODE_DIRECTIVE}" if primer else PLAN_MODE_DIRECTIVE
        if self._system_prompt:
            text = f"{self._system_prompt}\n\n{primer}" if primer else self._system_prompt
            head = [NeutralMessage("system", (TextPart(text),))]
        else:
            head = [neutral_user_message(primer)] if primer else []
        self._history[: self._primer_count] = head
        self._primer_count = len(head)

    def _set_tools_turn_token(self, token: object | None) -> None:
        setter = getattr(self._tools, "set_turn_token", None)
        if callable(setter):
            setter(token)

    def _drain_background_at_safe_boundary(
        self, turn_token: object
    ) -> tuple[BackgroundDelivery, ...]:
        """Drain completed background notifications into the history safely."""
        if self._cancel_event.is_set() or self._background is None:
            return ()
        notifications = self._background.take_pending_deliveries(turn_token)
        for item in notifications:
            self._history.append(
                neutral_user_message(format_background_notification(item))
            )
        return notifications

    def _commit_background(self, turn_token: object) -> None:
        if self._background is not None:
            self._background.commit_deliveries(turn_token)

    def _requeue_background(
        self, turn_token: object
    ) -> tuple[BackgroundDelivery, ...]:
        if self._background is None:
            return ()
        return self._background.requeue_deliveries(turn_token)

    def _terminate_turn_background(
        self, turn_token: object
    ) -> tuple[BackgroundCommandInfo, ...]:
        if self._background is None:
            return ()
        return self._background.terminate_turn(turn_token)

    def _fail_turn(
        self,
        code: str,
        message: str,
        next_steps: Sequence[str],
        snapshot: list[NeutralMessage],
        before_files: tuple[FileChange, ...],
        injected_steers: list[InboxItem],
        turn_token: object,
    ) -> TurnFailed:
        self._restore_history(snapshot)
        self._usage_tracker.rollback_turn()
        rolled_bg = self._requeue_background(turn_token)
        return TurnFailed(
            code,
            message,
            next_steps=tuple(next_steps),
            files=self._turn_files(before_files),
            rolled_back_steers=tuple(injected_steers),
            usage=self._usage_tracker.snapshot(),
            rolled_back_notifications=rolled_bg,
        )

    async def _cancel_turn(
        self,
        snapshot: list[NeutralMessage],
        before_files: tuple[FileChange, ...],
        injected_steers: list[InboxItem],
        turn_token: object,
    ) -> TurnCancelled:
        self._restore_history(snapshot)
        self._usage_tracker.rollback_turn()
        rolled_bg = self._requeue_background(turn_token)
        terminated_bg = self._terminate_turn_background(turn_token)
        await self._settle_subagents()
        return TurnCancelled(
            self._turn_files(before_files),
            rolled_back_steers=tuple(injected_steers),
            usage=self._usage_tracker.snapshot(),
            rolled_back_notifications=rolled_bg,
            terminated_background=terminated_bg,
        )

    def _drain_steers_at_safe_boundary(
        self, injected: list[InboxItem]
    ) -> tuple[InboxItem, ...]:
        """Drain pending steers at a safe step boundary into the history.

        Called only where every emitted tool call is already paired with its
        result and the next model request follows immediately. Once
        cancellation is set nothing is drained (the turn is unwinding and
        pending items stay for the user); otherwise every pending steer is
        appended as a neutral user message right here and recorded in
        ``injected`` so a later cancel or failure rolls the whole turn —
        steers included — back to its snapshot. Queue items are never touched.
        Each steer joins the history as the model receives it
        (:meth:`InboxItem.model_text`).
        """
        if self._cancel_event.is_set():
            return ()
        steers = self._inbox.drain_steers()
        for item in steers:
            self._history.append(neutral_user_message(item.model_text()))
        injected.extend(steers)
        return steers

    def _turn_files(self, before: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
        """Files this turn changed (diff of the tool ledger against ``before``)."""
        earlier = {change.path for change in before}
        return tuple(
            change
            for change in self._tools.changed_files()
            if change.path not in earlier
        )
