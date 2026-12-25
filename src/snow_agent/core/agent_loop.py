"""Agent turn loop for the built-in agent.

Only the effective request view is compacted. History, recovery and
rollback always use complete neutral messages. Mid-turn Steer and background
deliveries join history only at fully paired step boundaries.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .agent_background import (
    BackgroundCommandInfo,
    BackgroundDelivery,
    find_orphaned_background_commands,
    format_background_notification,
    format_orphaned_background_notice,
)
from .agent_capability_tools import AgentTools
from .agent_compaction import Compactor
from .agent_context import TRIGGER_PERCENT, build_primer, message_tokens
from .agent_events import (
    BackgroundNotificationDelivered,
    ModelRecoveryWait,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ThinkingEnded,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from .agent_history import HistoryView
from .agent_images import ImagePart
from .agent_inbox import InboxItem, SessionInbox
from .agent_models import ModelEntry, ThinkingChoice, read_api_key
from .agent_plan import AUTO, MODES, PLAN, mode_of
from .agent_prompt import subagent_system_prompt
from .agent_progress import TurnProgress
from .agent_progress_state import ProgressSnapshot
from .agent_recovery import PendingRequest, SaveRecovery, schedule_retry, wait_for_retry
from .agent_request_metrics import RequestTimer
from .agent_session_codec import new_session_id
from .agent_subagent_roles import SubagentRoles, plan_roles
from .agent_subagents import (
    SubagentRuns,
    SubagentTree,
    finalize_subagent_worktree,
    new_subagent_run_id,
    parse_subagent_args,
    prepare_subagent_worktree,
    resolve_subagent_model,
    run_subagent_to_completion,
)
from .agent_summary import Checkpoint
from .agent_tool_batch import execute_tool_call, run_batch
from .agent_tool_results import bounded_tool_result
from .agent_tool_schemas import HISTORY_SCHEMAS
from .agent_tools import FileChange, WorkspaceTools
from .agent_transport_retry import TransportRetries
from .agent_usage import ContextUsageSnapshot, SessionUsageTracker, resolve_context_window
from .agent_workspace_changes import TurnChanges, WorkspaceObserver
from .errors import SnowError
from .model_adapter import (
    AssistantDone,
    ModelAdapter,
    NeutralMessage,
    StreamDone,
    ToolCallInvalid,
    build_adapter,
    neutral_tool_results,
    neutral_user_message,
    normalize_neutral_message,
)
from .model_adapter import TextDelta as AdapterTextDelta
from .model_adapter import ThinkingDelta as AdapterThinkingDelta
from .model_adapter import ToolCall as AdapterToolCall
from .model_transport import ModelLimitError, _aclose_quietly, context_overflow

#: Module-level sentinel returned instead of an adapter event on cancel;
#: compared by identity only.
_CANCELLED = object()
_STEER_REQUESTED = object()


@dataclass
class LoopLimits:
    """Per-turn budget for the agent loop (a turn has no request or time limit)."""

    #: Max serialized bytes of one tool result envelope; paged tools except.
    max_tool_result_bytes: int = 64 * 1024


class AgentSession:
    """One conversation with one or more model entries over the agent tools.

    The workspace and skill primer precedes history across model switches.
    Interactive chat refreshes user rules once per turn. Turns are sequential.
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
        rule_loader: Callable[[], str] | None = None,
        initial_history: Sequence[NeutralMessage] = (),
        inbox: SessionInbox | None = None,
        system_prompt: str | None = None,
        subagent_roles: SubagentRoles | None = None,
        subagent_tree: SubagentTree | None = None,
        depth: int = 0,
        session_id: str | None = None,
        changes_sink: Callable[[str, str, Any], None] | None = None,
    ) -> None:
        self._entry = entry
        self._tools = tools
        reset_project = getattr(tools, "reset_project", None)
        if callable(reset_project):
            reset_project()
        self._limits = limits if limits is not None else LoopLimits()
        self._inbox = inbox if inbox is not None else SessionInbox()
        self._background = getattr(tools, "background", None)
        self._changes_sink = changes_sink
        self._active_changes: TurnChanges | None = None
        # A subagent session reports what it observes to its parent's ledger.
        self._observer = WorkspaceObserver(
            getattr(tools, "root", None), self._background, changes_sink
        )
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
        # The dynamic primer precedes restored messages and is never persisted.
        normalized_initial: list[NeutralMessage] = []
        for item in initial_history:
            normalized_initial.extend(normalize_neutral_message(item))
        self._orphaned_background = find_orphaned_background_commands(normalized_initial)
        if self._orphaned_background:
            orphan_notice = format_orphaned_background_notice(self._orphaned_background)
            primer = f"{primer}\n\n{orphan_notice}" if primer else orphan_notice
        self._system_prompt = system_prompt
        self._base_primer = primer
        self._rule_loader = rule_loader
        self._rules = ""
        self._history: list[NeutralMessage] = []
        self._primer_count = 0
        self._write_primer()
        self._history.extend(normalized_initial)
        self._progress = self._committed_progress = TurnProgress()
        self._cancel_event = asyncio.Event()
        self.checkpoint: Checkpoint | None = None
        self._result_excerpts: dict[int, NeutralMessage] = {}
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
    def progress_snapshot(self) -> ProgressSnapshot:
        """Most recent paired step or delivery, scoped to the latest input."""
        return self._progress.snapshot

    @property
    def usage_snapshot(self) -> ContextUsageSnapshot:
        """The current token usage / context occupancy snapshot."""
        return self._usage_tracker.snapshot()

    def needs_compaction(self, threshold: float = TRIGGER_PERCENT / 100) -> bool:
        """Whether the context window occupancy reached ``threshold``.

        Uses the last occupancy snapshot, independent of request estimates.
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
        """How many leading messages are the session primer (system and dynamic user)."""
        return self._primer_count

    def _project(self):
        return getattr(self._tools, "project", None)

    @property
    def conversation_history(self) -> tuple[NeutralMessage, ...]:
        """The persistable conversation history: everything but the primer.

        Failed or cancelled turns restore this view to its pre-turn snapshot
        together with the full history, so a finished turn's delta is always
        ``conversation_history[<persisted count>:]``.
        """
        return tuple(self._history[self._primer_count :])

    def extend_reference_history(self, messages: Sequence[NeutralMessage]) -> None:
        """Append completed, already-paired reference messages to an idle companion."""
        if self._running:
            raise SnowError("turn_in_progress", "Reference history needs an idle session.")
        self._history.extend(messages)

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
        self._result_excerpts = {}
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
        tools = self._tools
        schemas = (
            tools.schemas(history=self._depth == 0)
            if isinstance(tools, AgentTools) else tools.schemas()
        )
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
            if runs.closed:
                raise SnowError("turn_cancelled", "This session is closing.")
            run_id = new_subagent_run_id()
            wt = None
            if role.isolation == "worktree":
                wt = await asyncio.to_thread(
                    prepare_subagent_worktree,
                    tools.root,
                    role=role,
                    run_id=run_id,
                    config_dir=tools.config_dir,
                )
            try:
                child_tools = (
                    tools.for_subagent(role.tools, root=wt.effective_cwd, worktree=wt.context)
                    if wt is not None
                    else tools.for_subagent(role.tools)
                )
                child = AgentSession(
                    entry,
                    child_tools,
                    limits=LoopLimits(self._limits.max_tool_result_bytes),
                    thinking=thinking,
                    primer=child_tools.primer(),
                    system_prompt=subagent_system_prompt(role.system_prompt),
                    depth=self._depth + 1,
                    changes_sink=None if wt is not None else self._observer.note,
                )
            except BaseException:
                if wt is not None:
                    await asyncio.to_thread(
                        finalize_subagent_worktree, wt, config_dir=tools.config_dir
                    )
                raise
            return await runs.start(
                role_id,
                run_id=run_id,
                background=background,
                tree=tree,
                limit=self._limits.max_tool_result_bytes,
                drive=lambda: run_subagent_to_completion(
                    child, task, key, worktree=wt, config_dir=tools.config_dir
                ),
                cancel=child.cancel,
                on_skip_cleanup=(
                    (lambda: finalize_subagent_worktree(wt, config_dir=tools.config_dir))
                    if wt is not None
                    else None
                ),
            )
        except SnowError as err:
            result = {"ok": False, "error": {"code": err.code, "message": err.message}}
            return bounded_tool_result(result, self._limits.max_tool_result_bytes)

    def _interrupt_tools(self) -> None:
        """Interrupt the tool set if it supports it (terminates a running Bash).

        Safe on every exit path: tool sets without ``interrupt`` and idle
        tool sets are both no-ops.
        """
        interrupt = getattr(self._tools, "interrupt", None)
        if callable(interrupt):
            interrupt()

    def _compactor(self) -> Compactor:
        paths = self.entry.api_key_path, getattr(self._tools, "model_config_path", None)
        return Compactor(
            self.checkpoint, self._usage_tracker, tuple(p.name for p in paths if p),
            replacements=self._result_excerpts,
        )

    async def compact(self, api_key, *, save=None) -> AsyncIterator[TurnEvent]:
        """Compact idle history without a user turn or another history message."""
        if self._running:
            raise SnowError("turn_in_progress", "Wait for the active turn to finish.")
        self._running = True
        self._cancel_event = asyncio.Event()
        compactor = self._compactor()
        try:
            async for event in compactor.process(
                self._history, self._primer_count, self._schemas(), self._adapter,
                api_key, self._thinking, self._cancel_event, manual=True, save=save,
                project=self._project(),
            ):
                if compactor.current is not self.checkpoint:
                    self.checkpoint = compactor.current
                    self._result_excerpts = compactor.replacements
                yield event
        finally:
            self._running = False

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
        """Run one turn, rolling back uncommitted history and deliveries on failure."""
        if self._running:
            raise SnowError(
                "turn_in_progress",
                "A turn is already running in this session.",
                next_steps=(
                    "Wait for the current turn to finish or cancel it,"
                    " then submit the task again.",
                ),
            )
        if self._rule_loader is not None:
            self._rules = self._rule_loader()
            self._write_primer()
        if pending is not None:
            self.set_mode(pending.mode)
        self._running = True
        compactor = self._compactor()
        overflow_size = None
        retried = False
        snapshot = self.conversation_history
        changes = TurnChanges(self._observer)
        self._active_changes = changes
        self._usage_tracker.begin_turn()
        # A fresh event per turn keeps the flag bound to the running loop
        # and drops stale cancellation requests from between turns.
        self._cancel_event = asyncio.Event()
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

        async def files(*, final: bool = True) -> tuple[FileChange, ...]:
            return (*earlier_files, *(
                item for item in await changes.refresh(final=final) if item.path not in earlier_paths
            ))

        earlier_paths = {item.path for item in earlier_files}

        def commit() -> ContextUsageSnapshot:
            nonlocal committed
            self._commit_background(turn_token)
            self._orphaned_background = ()
            self.checkpoint = compactor.current
            self._result_excerpts = compactor.replacements
            self._committed_progress = self._progress
            committed = True
            return self._usage_tracker.finish_turn()

        async def save_boundary(saved_files: tuple[FileChange, ...] | None = None) -> None:
            if save_recovery is not None and recovery is not None:
                save_recovery(PendingRequest(
                    recovery, self.conversation_history[len(snapshot):],
                    saved_files if saved_files is not None else await files(final=False),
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
            start = len(self._history) - self._primer_count
            self._progress = TurnProgress(
                start, self._committed_progress, followup=bool(initial_notifications)
            )
            if pending is None:
                user = neutral_user_message(user_text)
                for item in initial_notifications:
                    user = replace(user, progress=self._progress.deliver(start, item))
                self._history.append(user)
            else:
                self._history.extend(pending.messages)
                self._progress.resume(pending.messages)
            request_no = sum(m.role == "assistant" for m in pending.messages) if pending else 0
            retry_at = recovery.retry_at if recovery is not None else None
            report_retry = False
            transport = TransportRetries()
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
                        snapshot, changes, injected_steers, turn_token
                    )
                    return
                if self._inbox.has_steers:
                    # Paired history: the steer joins the next request instead
                    # of waiting for a recovery deadline.
                    steers = self._drain_steers_at_safe_boundary(injected_steers)
                    if steers:
                        await save_boundary()
                        yield SteerInjected(items=steers)
                attempted = False
                async for progress in compactor.process(
                    self._history, self._primer_count, self._schemas(), self._adapter,
                    api_key, self._thinking, self._cancel_event,
                    turn_start=len(snapshot), overflow_size=overflow_size,
                    project=self._project(),
                ):
                    attempted = True
                    yield progress
                request = compactor.request
                events = self._drain_boundary(
                    injected_steers, turn_token, include_bg=attempted
                )
                if events:
                    await save_boundary()
                    for ev in events:
                        yield ev
                    request = compactor.prepare(self._history, self._primer_count, request.tools)
                if self._cancel_event.is_set():
                    yield await self._cancel_turn(
                        snapshot, changes, injected_steers, turn_token
                    )
                    return
                if overflow_size is not None:
                    if request.budget.input_tokens >= overflow_size:
                        err = context_overflow()
                        yield await self._fail_turn(
                            err.code, err.message, err.next_steps, snapshot, changes,
                            injected_steers, turn_token,
                        )
                        return
                    retried, overflow_size = True, None
                timer = RequestTimer()
                project = self._project()
                if project is not None:
                    project.commit()
                stream = self._adapter.stream(
                    request.messages, request.tools, api_key, thinking=self._thinking
                )
                anext_task: asyncio.Future[Any] | None = None
                cancel_task = loop.create_task(self._cancel_event.wait())
                steer_task = loop.create_task(self._inbox.wait_for_steer())
                text_parts: list[str] = []
                batch: list[AdapterToolCall | ToolCallInvalid] = []
                assistant_message: Any = None
                failure: SnowError | None = None
                redirected = visible = False
                try:
                    while True:
                        event, anext_task = await self._next_adapter_event(
                            stream, anext_task, cancel_task,
                            steer_task if assistant_message is None else None,
                        )
                        if event is _CANCELLED:
                            yield await self._cancel_turn(
                                snapshot, changes, injected_steers, turn_token
                            )
                            return
                        if event is _STEER_REQUESTED:
                            if self._inbox.has_steers:
                                redirected = True
                                break
                            steer_task = loop.create_task(self._inbox.wait_for_steer())
                            continue
                        timer.observe(event)
                        if isinstance(event, AdapterTextDelta):
                            visible |= bool(event.text)
                            text_parts.append(event.text)
                            yield TextDelta(event.text)
                        elif isinstance(event, AdapterThinkingDelta):
                            # Display-only passthrough: reasoning never joins
                            # text_parts, so the reply stays thought-free.
                            visible |= bool(event.text)
                            yield ThinkingDelta(event.text)
                        elif isinstance(event, ThinkingEnded):
                            yield event
                        elif isinstance(event, (AdapterToolCall, ToolCallInvalid)):
                            batch.append(event)
                        elif isinstance(event, AssistantDone):
                            assistant_message = event.message
                        elif isinstance(event, StreamDone):
                            # Billed usage survives a later turn rollback.
                            self._usage_tracker.record_request(event.usage)
                            continue
                except StopAsyncIteration:
                    timer.end_model()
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
                    # Partial response stays local; the loop start joins the steer.
                    continue
                if (
                    failure is not None and failure.code == "model_context_overflow"
                    and not (retried or visible or batch or assistant_message is not None)
                ):
                    project = self._project()
                    if project is not None:
                        project.shrink()
                    overflow_size = request.budget.input_tokens
                    continue
                if isinstance(failure, ModelLimitError) and assistant_message is None:
                    if recovery is not None and recovery.keeps_wait(forced, failure.signal):
                        retry_at, report_retry = recovery.retry_at, False
                        continue
                    recovery = schedule_retry(failure.signal, recovery)
                    if recovery.waiting:
                        await save_boundary()
                        retry_at = recovery.retry_at
                        report_retry = True
                        continue
                    failure = recovery.error(pending=save_recovery is not None)
                if await transport.again(
                    failure, assistant_message is None, self._cancel_event, self._inbox
                ):
                    yield TransportRetry()
                    continue
                if failure is not None and recovery is not None and save_recovery is not None:
                    # Preserve the paired request on an indefinite quota pause or
                    # a different provider failure during recovery.
                    recovery = replace(recovery, waiting=False)
                    saved_files = await files()
                    await save_boundary(saved_files)
                    self._commit_background(turn_token)
                    self._restore_history(snapshot)
                    self._usage_tracker.rollback_turn()
                    yield TurnFailed(
                        failure.code, failure.message, failure.next_steps, saved_files,
                        usage=self._usage_tracker.snapshot(), recovery=recovery,
                        details=failure.details,
                    )
                    return
                if failure is not None:
                    yield await self._fail_turn(
                        failure.code,
                        failure.message,
                        failure.next_steps,
                        snapshot,
                        changes,
                        injected_steers,
                        turn_token,
                        details=failure.details,
                    )
                    return
                if assistant_message is None:
                    yield await self._fail_turn(
                        "model_stream_interrupted",
                        f"The response stream of model {self._entry.id!r} ended"
                        " without a complete assistant message.",
                        ("Retry the task; if it persists, switch models.",),
                        snapshot,
                        changes,
                        injected_steers,
                        turn_token,
                    )
                    return

                transport.reset()
                if recovery is not None:
                    recovery = replace(
                        recovery, retry_at=None, short_attempts=0, short_seconds=0,
                        deferred=(), waiting=True,
                    )
                retried = False
                request_no += 1
                response = normalize_neutral_message(assistant_message)
                if not batch:
                    index = len(self._history) - self._primer_count + len(response) - 1
                    response[-1] = replace(
                        response[-1], request_metrics=timer.metrics(request_no, request.budget),
                        progress=self._progress.step(index, response[-1], ()),
                    )
                view = None
                if self._depth == 0 and isinstance(self._tools, AgentTools) and any(
                    c.name in HISTORY_SCHEMAS and self._tools.allows(c.name) for c in batch
                ):
                    view = HistoryView(
                        self.conversation_history, compactor.policy(api_key),
                        self._cancel_event.is_set,
                    )
                self._history.extend(response)
                # Include this response in the context estimate.
                self._usage_tracker.update_context(
                    (*request.messages, *response),
                    estimate=request.budget.input_tokens + sum(map(message_tokens, response)),
                )
                yield UsageUpdated(self._usage_tracker.snapshot())
                if not batch:
                    if self._cancel_event.is_set():
                        yield await self._cancel_turn(
                            snapshot, changes, injected_steers, turn_token
                        )
                        return
                    events = self._drain_boundary(injected_steers, turn_token)
                    if events:
                        await save_boundary()
                        for ev in events:
                            yield ev
                        continue
                    finished_files = await files()
                    if self._cancel_event.is_set():
                        yield await self._cancel_turn(snapshot, changes, injected_steers, turn_token)
                        return
                    yield TurnFinished("".join(text_parts), finished_files, usage=commit())
                    return

                completed: dict[int, dict[str, Any]] = {}
                completed_images: dict[int, tuple[ImagePart, ...]] = {}
                batch_stream = run_batch(
                    batch,
                    execute=lambda call, view=view, imgs=completed_images: self._run_tool(
                        call, view, imgs
                    ),
                    subagent=(lambda args: self._call_subagent(args, api_key))
                    if self._subagents is not None else None,
                    cancelled=self._cancel_event,
                    interrupt=self._stop_batch,
                    project=self._project(),
                )
                try:
                    async with aclosing(batch_stream):
                        async for event in batch_stream:
                            if isinstance(event, ToolCallStarted):
                                yield event
                                if event.arguments is not None and not self._cancel_event.is_set():
                                    await changes.before_tool(event.name, event.arguments)
                                continue
                            call = batch[event.index]
                            duration_ms = timer.record_tool(event.start, event.end)
                            bounded = event.result
                            completed[event.index] = bounded
                            # Settled before the next call is admitted, so nothing
                            # else of this turn runs inside a Bash observation.
                            await changes.after_tool(call.name, bounded)
                            yield ToolCallFinished.from_result(
                                call, bounded, duration_ms, event.display
                            )
                    if not self._cancel_event.is_set():
                        results = [completed[i] for i in range(len(batch))]
                except Exception:  # noqa: BLE001 - a broken tool round must
                    # not escape the loop and corrupt the session state
                    self._interrupt_tools()
                    yield await self._fail_turn(
                        "tool_execution_failed",
                        "Tool batch processing failed unexpectedly; the turn was"
                        " stopped and the conversation restored.",
                        ("Retry the task; if it persists, simplify it.",),
                        snapshot,
                        changes,
                        injected_steers,
                        turn_token,
                    )
                    return
                if self._cancel_event.is_set():
                    # Cancelled between or during tool calls (the interrupted
                    # call's result was discarded): the snapshot restore keeps
                    # the protocol history free of half-paired tool calls.
                    yield await self._cancel_turn(
                        snapshot, changes, injected_steers, turn_token
                    )
                    return
                metrics = timer.metrics(
                    request_no, request.budget, calls=len(results),
                    errors=sum(not result.get("ok") for result in results),
                )
                result_images = [completed_images.get(id(call), ()) for call in batch]
                paired = neutral_tool_results(batch, results, result_images)
                index = len(self._history) - self._primer_count - 1
                assistant = replace(self._history[-1], request_metrics=metrics)
                step = self._progress.step(index, assistant, paired)
                self._history[-1] = replace(assistant, progress=step)
                self._history.extend(paired)
                project = self._project()
                if project is not None:
                    project.observe(len(self._history) - self._primer_count)
                for ev in self._drain_boundary(injected_steers, turn_token):
                    yield ev
                await save_boundary()
        except SnowError:
            self._restore_history(snapshot)
            self._usage_tracker.rollback_turn()
            raise
        except asyncio.CancelledError:
            self._interrupt_tools()
            yield await self._cancel_turn(
                snapshot, changes, injected_steers, turn_token
            )
        except GeneratorExit:
            if committed:
                raise
            self._interrupt_tools()
            self._restore_history(snapshot)
            self._usage_tracker.rollback_turn()
            self._requeue_background(turn_token)
            self._terminate_turn_background(turn_token)
            await self._settle_subagents()
            raise
        finally:
            self._running = False
            self._active_changes = None
            self._set_tools_turn_token(None)
            # Exit paths without a terminal event leave a running call unobserved.
            changes.abandon()
            if not committed:
                self._requeue_background(turn_token)

    # ---- per-request consumption ---------------------------------------------------

    async def _next_adapter_event(
        self,
        stream: Any,
        anext_task: asyncio.Future[Any] | None,
        cancel_task: asyncio.Future[Any],
        steer_task: asyncio.Task[None] | None,
    ) -> tuple[Any, asyncio.Future[Any] | None]:
        """Return the event or interruption sentinel and any unread stream task."""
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

    def _stop_batch(self) -> None:
        self.cancel()
        self._interrupt_tools()

    def _take_tool_images(self) -> tuple[ImagePart, ...]:
        for holder in (
            self._tools,
            getattr(self._tools, "workspace", None),
            getattr(self._tools, "_workspace", None),
        ):
            take = getattr(holder, "take_last_images", None)
            if callable(take):
                images = take()
                return tuple(images) if images else ()
        return ()

    def _run_tool(
        self,
        call: AdapterToolCall | ToolCallInvalid,
        view: HistoryView | None,
        images_by_call: dict[int, tuple[ImagePart, ...]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        result, display = execute_tool_call(
            self._tools, call, view, self._limits.max_tool_result_bytes
        )
        images = self._take_tool_images()
        if images_by_call is not None and images and result.get("ok") is True:
            images_by_call[id(call)] = images
        return result, display

    # ---- helpers -----------------------------------------------------------------

    def _restore_history(self, snapshot: tuple[NeutralMessage, ...]) -> None:
        # A Plan handoff may have changed even the length of the current head.
        self._history[self._primer_count :] = snapshot
        self._progress = self._committed_progress
        project = self._project()
        if project is not None:
            project.discard_after(len(snapshot))

    def _write_primer(self) -> None:
        head = build_primer(
            self._system_prompt, self._base_primer, rules=self._rules,
            plan_mode=self._depth == 0 and self.mode == PLAN,
        )
        self._history[: self._primer_count] = head
        self._primer_count = len(head)

    def rebind_workspace(
        self,
        *,
        primer: str | None,
        workspace_root: Path | None,
        rule_loader: Callable[[], str] | None = None,
    ) -> None:
        """Refresh primer, rules and workspace observer in-place without dropping history."""
        self._base_primer = primer
        self._rule_loader = rule_loader
        self._rules = rule_loader() if rule_loader is not None else ""
        self._write_primer()
        self._observer.close()
        self._background = getattr(self._tools, "background", None)
        self._observer = WorkspaceObserver(workspace_root, self._background, self._changes_sink)
        if self._active_changes is not None:
            self._active_changes.rebind(self._observer)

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
            self._history.append(replace(
                neutral_user_message(format_background_notification(item)),
                progress=self._progress.deliver(len(self._history) - self._primer_count, item),
            ))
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

    async def _fail_turn(
        self,
        code: str,
        message: str,
        next_steps: Sequence[str],
        snapshot: tuple[NeutralMessage, ...],
        changes: TurnChanges,
        injected_steers: list[InboxItem],
        turn_token: object,
        details: dict[str, Any] | None = None,
    ) -> TurnFailed:
        self._restore_history(snapshot)
        self._usage_tracker.rollback_turn()
        rolled_bg = self._requeue_background(turn_token)
        return TurnFailed(
            code,
            message,
            next_steps=tuple(next_steps),
            files=await changes.refresh(final=True),
            rolled_back_steers=tuple(injected_steers),
            usage=self._usage_tracker.snapshot(),
            rolled_back_notifications=rolled_bg,
            details=details,
        )

    async def _cancel_turn(
        self,
        snapshot: tuple[NeutralMessage, ...],
        changes: TurnChanges,
        injected_steers: list[InboxItem],
        turn_token: object,
    ) -> TurnCancelled:
        self._restore_history(snapshot)
        self._usage_tracker.rollback_turn()
        rolled_bg = self._requeue_background(turn_token)
        terminated_bg = self._terminate_turn_background(turn_token)
        await self._settle_subagents()
        if terminated_bg:
            # Their exit notices may still be in flight; settle them in this turn.
            await asyncio.to_thread(
                self._observer.flush, [item.command_id for item in terminated_bg]
            )
        return TurnCancelled(
            await changes.refresh(final=True),
            rolled_back_steers=tuple(injected_steers),
            usage=self._usage_tracker.snapshot(),
            rolled_back_notifications=rolled_bg,
            terminated_background=terminated_bg,
        )

    def _drain_boundary(
        self, injected: list[InboxItem], turn_token: object, *, include_bg: bool = True
    ) -> list[TurnEvent]:
        events: list[TurnEvent] = []
        steers = self._drain_steers_at_safe_boundary(injected)
        if steers:
            events.append(SteerInjected(items=steers))
        if include_bg:
            bg = self._drain_background_at_safe_boundary(turn_token)
            if bg:
                events.append(BackgroundNotificationDelivered(notifications=bg))
        return events

    def _drain_steers_at_safe_boundary(
        self, injected: list[InboxItem]
    ) -> tuple[InboxItem, ...]:
        """Inject queued steers at a paired history boundary."""
        if self._cancel_event.is_set():
            return ()
        steers = self._inbox.drain_steers()
        for item in steers:
            self._progress.steer(len(self._history) - self._primer_count)
            self._history.append(neutral_user_message(item.model_text()))
        injected.extend(steers)
        return steers
