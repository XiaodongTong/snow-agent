"""In-process ``AgentRuntime`` owning one root built-in agent session lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .. import agent_buddy_store
from ..agent_background import BackgroundCommandInfo
from ..agent_buddies import BuddyConfig, buddy_thinking
from ..agent_buddy_context import BuddyHistoryView, BuddyTurn, buddy_history, main_references
from ..agent_evidence import EvidencePolicy
from ..agent_goal import (
    STOP_USER_INTERRUPTED,
    GoalBudget,
    GoalCriteria,
)
from ..agent_inbox import Delivery, InboxItem, SessionInbox
from ..agent_models import ModelEntry, ModelsConfig, ThinkingChoice, read_api_key
from ..agent_plan import (
    AUTO,
    PLAN,
    QUESTION_TOOL,
    InteractionRequest,
)
from ..agent_recovery import PendingRequest
from ..agent_usage import ContextUsageSnapshot
from ..agent_worktree import ENTER_WORKTREE_TOOL, EnsuredWorktree, WorktreeContext
from ..errors import SnowError
from ..logutil import log_event
from ..model_messages import NeutralMessage, TextPart, neutral_user_message
from .buddy_gate import admitted_exchange
from .context import (
    ActivityState,
    EventHub,
    GoalState,
    InputState,
    ModelCatalog,
    RuntimeObserver,
    RuntimeState,
    SessionBinding,
    TaskAccumulator,
    TurnView,
)
from .events import (
    InteractionRequested,
    InteractionResolved,
    ModeChanged,
    RuntimeNote,
    StateChanged,
    TaskCompleted,
    TurnCommitted,
)
from .goal.driver import GoalDriver
from .loop.completion import evaluate_completion
from .loop.driver import TurnLoop
from .loop.single_turn import TurnInput
from .session.assembly import AssembledSession, open_runtime_session
from .session.side import side_spec, side_thinking
from .session.switching import SessionSwitcher
from .session.worktree import WorktreeController
from .state import (
    ModelSwitchResult,
    RuntimeCapabilities,
    RuntimeOutcome,
    RuntimeSnapshot,
    RuntimeSpec,
    SessionInfo,
    SubmitResult,
)


@dataclass(frozen=True)
class _BuddyChild:
    runtime: AgentRuntime
    session: Any
    buddy: BuddyConfig
    lookup: BuddyHistoryView | None
    policy: EvidencePolicy


class AgentRuntime:
    """Single lifecycle and scheduling owner for one built-in agent root session."""

    def __init__(self, spec: RuntimeSpec, *, assembled: AssembledSession | None = None) -> None:
        loaded = assembled if assembled is not None else open_runtime_session(spec)
        self.capabilities: RuntimeCapabilities = spec.capabilities
        self._events = EventHub(current_loop=lambda: self._state.activity.loop)
        self._buddy_turns: dict[str, list[BuddyTurn]] = {}
        self._buddy_runtimes: dict[str, _BuddyChild] = {}
        self._buddy_tasks: dict[str, asyncio.Task[RuntimeOutcome]] = {}
        self._buddy_admission_tasks: dict[str, asyncio.Task[Any]] = {}
        inbox = SessionInbox()
        binding = SessionBinding(
            on_background_event=self._on_bg_thread_event,
            on_interaction_request=self._on_interaction_thread_request,
            session=loaded.session,
            tools=loaded.tools,
            persistence=loaded.persistence,
            entry=loaded.entry,
            thinking=loaded.thinking,
            info=loaded.info,
            owns_tools=loaded.owns_tools,
            inbox=inbox,
        )
        self._state = RuntimeState(
            spec=spec,
            capabilities=spec.capabilities,
            session_factory=spec.session_factory,
            reviewer_session_factory=spec.reviewer_session_factory,
            tools_factory=spec.tools_factory,
            binding=binding,
            activity=ActivityState(),
            inputs=InputState(inbox=inbox),
            view=TurnView(),
            goal=GoalState(),
            task=TaskAccumulator(),
            catalog=ModelCatalog(
                entries=loaded.entries,
                config_path=loaded.config_path,
                default_model_id=loaded.default_model_id,
            ),
        )
        self._turn_loop = TurnLoop(
            binding=binding,
            activity=self._state.activity,
            inputs=self._state.inputs,
            view=self._state.view,
            goal=self._state.goal,
            task=self._state.task,
            events=self._events,
            emit_state=self._emit_state,
            retry_pending=self.retry_request,
            save_transcript=self.save_turn_transcript,
        )
        self._goals = GoalDriver(
            binding=binding,
            activity=self._state.activity,
            inputs=self._state.inputs,
            view=self._state.view,
            goal=self._state.goal,
            task=self._state.task,
            catalog=self._state.catalog,
            events=self._events,
            capabilities=self.capabilities,
            reviewer_session_factory=self._state.reviewer_session_factory,
            loop=self._turn_loop,
            emit_state=self._emit_state,
        )
        self._switcher = SessionSwitcher(
            binding=binding,
            activity=self._state.activity,
            goal=self._state.goal,
            inputs=self._state.inputs,
            view=self._state.view,
            events=self._events,
            capabilities=self.capabilities,
            session_factory=lambda: self._state.session_factory,
            tools_factory=self._state.tools_factory,
            catalog=self._state.catalog,
            emit_state=self._emit_state,
            check_allowed=self.check_switch_allowed,
            close_children=self._close_children,
            close_idle_buddies=self._close_all_buddies_sync,
            refresh_usage_snapshot=self._turn_loop.refresh_usage_snapshot,
            set_tools_mode=self._set_tools_mode,
            terminate_all_background=self._terminate_all_background,
        )
        self._worktree = WorktreeController(
            binding=binding,
            activity=self._state.activity,
            goal=self._state.goal,
            inputs=self._state.inputs,
            events=self._events,
            capabilities=self.capabilities,
            emit_state=self._emit_state,
            check_allowed=self.check_switch_allowed,
            close_idle_buddies=self._close_all_buddies_sync,
            refresh_usage_snapshot=self._turn_loop.refresh_usage_snapshot,
        )
        binding.bind_session_inbox()
        binding.subscribe_background(self._state.activity.generation)
        binding.bind_interaction(
            self._state.activity.generation, interactive=self.capabilities.interactive
        )

    @classmethod
    def open(cls, spec: RuntimeSpec) -> AgentRuntime:
        return cls(spec)

    # ---- read-only metadata & snapshots --------------------------------------------

    @property
    def info(self) -> SessionInfo:
        return self._state.binding.info

    @property
    def session_id(self) -> str | None:
        return self._state.binding.session_id

    @property
    def cwd(self) -> Path:
        return self._state.binding.cwd

    @property
    def worktree(self) -> WorktreeContext | None:
        return self._state.binding.worktree

    @property
    def entry(self) -> ModelEntry:
        return self._state.binding.entry

    @property
    def entries(self) -> tuple[ModelEntry, ...]:
        return self._state.catalog.entries

    @property
    def thinking(self) -> ThinkingChoice | None:
        return self._state.binding.thinking

    @property
    def config_path(self) -> Path | None:
        return self._state.catalog.config_path

    @property
    def default_model_id(self) -> str | None:
        return self._state.catalog.default_model_id

    @property
    def mode(self) -> str:
        return self._state.binding.mode

    @property
    def turn_running(self) -> bool:
        return self._state.activity.active_run is not None

    @property
    def goal_running(self) -> bool:
        return self._state.goal.running

    @property
    def pending_request(self) -> PendingRequest | None:
        return self._state.binding.pending_request

    @property
    def request_paused(self) -> bool:
        return self.pending_request is not None and not self.turn_running

    @property
    def has_running_subagents(self) -> bool:
        return self._state.binding.has_running_subagents

    @property
    def has_background_support(self) -> bool:
        return self._state.binding.background_manager() is not None

    @property
    def has_background_work(self) -> bool:
        return self._state.binding.has_background_work()

    @property
    def closed(self) -> bool:
        return self._state.activity.closed

    @property
    def persistent(self) -> bool:
        return self._state.binding.persistence is not None

    def snapshot(self) -> RuntimeSnapshot:
        """Return a read-only point-in-time snapshot of all runtime state."""
        binding = self._state.binding
        activity = self._state.activity
        view = self._state.view
        mgr = binding.background_manager()
        running_bg = mgr.running_commands(include_output=False) if mgr is not None else ()
        goal = self._state.goal
        goal_snap = goal.machine.snapshot() if goal.machine is not None else None
        goal_elapsed = (
            goal.machine.active_elapsed()
            if self.goal_running and goal.machine is not None
            else None
        )
        persisted = (
            bool(getattr(binding.persistence, "persisted", False))
            if binding.persistence is not None
            else False
        )
        turn_count = (
            int(getattr(binding.persistence, "turn_count", 0))
            if binding.persistence is not None
            else 0
        )
        return RuntimeSnapshot(
            session_id=binding.session_id,
            cwd=binding.cwd,
            entry=binding.entry,
            thinking=binding.thinking,
            mode=binding.mode,
            phase=activity.phase,
            turn_running=activity.turn_running,
            stopping=activity.stopping,
            streaming_text=view.stream_kind == "text",
            streaming_thinking=view.stream_kind == "thinking",
            awaiting_steered_reply=view.awaiting_steered_reply,
            last_outcome=view.last_outcome,
            inbox_paused=self._state.inputs.inbox_paused,
            notifications_paused=self._state.inputs.notifications_paused,
            pending_items=self._state.inputs.inbox.pending_items,
            pending_steers=self._state.inputs.inbox.pending_steers,
            pending_queues=self._state.inputs.inbox.pending_queues,
            running_tools=tuple(view.tools_running.items()),
            current_tool=", ".join(view.tools_running.values()) or None,
            background_running_count=len(running_bg),
            background_commands=running_bg,
            has_running_subagents=binding.has_running_subagents,
            model_wait=view.model_wait,
            pending_request=binding.pending_request,
            request_paused=self.request_paused,
            interaction=view.pending_interaction,
            goal=goal_snap,
            goal_running=self.goal_running,
            goal_active_elapsed=goal_elapsed,
            goal_check_progress=goal.check_progress,
            usage=view.usage_snapshot,
            persisted=persisted,
            turn_count=turn_count,
            orphaned_background=tuple(getattr(binding.session, "orphaned_background", ()) or ()),
            worktree=binding.worktree,
        )

    # ---- observation & event loop binding ------------------------------------------

    def attach_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        self._state.activity.attach_loop(loop)

    def subscribe(self, observer: RuntimeObserver) -> Callable[[], None]:
        return self._events.subscribe(observer)

    def _emit_state(self) -> None:
        self._events.emit_sync(StateChanged(self.snapshot()))
        self._state.activity.wake()

    # ---- skills & user input -------------------------------------------------------

    def list_skills(self) -> Any:
        lister = getattr(self._state.binding.tools, "list_skills", None)
        return lister() if callable(lister) else None

    def try_submit_skill(self, text: str) -> SubmitResult:
        resolver = getattr(self._state.binding.tools, "resolve_skill", None)
        if not callable(resolver):
            return SubmitResult(accepted=False, kind="rejected", reason="skills_unavailable")
        invocation = resolver(text)
        if invocation is None:
            return SubmitResult(accepted=False, kind="rejected", reason="not_a_skill")
        return self.submit(text, delivery="queue", task_text=invocation.text, resolve_skill=False)

    def submit(
        self,
        text: str,
        *,
        delivery: Delivery = "queue",
        resume_if_paused: bool = True,
        task_text: str | None = None,
        resolve_skill: bool = True,
    ) -> SubmitResult:
        activity = self._state.activity
        if activity.closed or activity.closing or activity.phase == "switching":
            return SubmitResult(accepted=False, kind="rejected", reason="runtime_unavailable")
        if not isinstance(text, str) or not text.strip():
            raise SnowError(
                "invalid_task_input",
                "The task text is empty.",
                next_steps=("Pass a non-empty message or task.",),
            )
        if not self.capabilities.interactive and self.pending_request is not None:
            self._state.binding.persistence.require_no_pending()

        effective_task_text = task_text
        if effective_task_text is None and resolve_skill:
            resolver = getattr(self._state.binding.tools, "resolve_skill", None)
            if callable(resolver):
                invocation = resolver(text)
                if invocation is not None:
                    effective_task_text = invocation.text

        goal = self._state.goal.machine
        if goal is not None and self.goal_running:
            goal.add_steering((effective_task_text or text,))
            log_event("agent_goal_steering_enqueued", pending=len(goal.pending_steering))
            self._emit_state()
            return SubmitResult(accepted=True, kind="goal_steering")
        if goal is not None and goal.status == "paused":
            goal.intervened_while_paused = True

        item = self._state.inputs.inbox.enqueue(text, delivery, task_text=effective_task_text)
        log_event(
            "agent_inbox_enqueued",
            delivery=item.delivery,
            pending_steers=len(self._state.inputs.inbox.pending_steers),
            pending_queues=len(self._state.inputs.inbox.pending_queues),
        )
        if not self.turn_running and resume_if_paused:
            self._state.inputs.inbox_paused = False
            self._state.inputs.notifications_paused = False
        if not self.turn_running and not self.capabilities.interactive:
            self._state.task.reset("turn", self._state.goal)
        self._turn_loop.pump()
        return SubmitResult(accepted=True, kind="inbox", item=item)

    def ask_side(self, question: str, observer: RuntimeObserver) -> asyncio.Task[RuntimeOutcome]:
        """Run one independent question. Its events go only to its own observer."""
        activity = self._state.activity
        if (
            not self.capabilities.interactive
            or activity.closing
            or activity.closed
            or activity.phase == "switching"
        ):
            raise SnowError("runtime_unavailable", "Side questions need an active chat.")
        if not question.strip():
            raise SnowError("invalid_task_input", "A side question is required.")
        spec = side_spec(
            self._state.binding, self.config_path, self._state.session_factory,
            self._state.view.partial_answer,
        )

        async def run() -> RuntimeOutcome:
            child = AgentRuntime.open(spec)
            unsubscribe = child.subscribe(observer)
            try:
                child.submit(question, resolve_skill=False)
                return await child.wait_for_completion()
            finally:
                unsubscribe()
                await child.close()

        task = activity.ensure_loop().create_task(run())
        activity.side_tasks.add(task)
        task.add_done_callback(activity.side_tasks.discard)
        return task

    def follow_buddy(
        self, buddy: BuddyConfig, turn: TurnCommitted, respond: Callable[[BuddyConfig, str], None],
    ) -> None:
        """Keep only the latest pending decision for each active Buddy."""
        activity = self._state.activity
        if (
            not self.capabilities.interactive or activity.closing or activity.closed
            or not buddy.on_main_reply or not turn.reply.strip()
            or turn.session_id != self.session_id
        ):
            return
        key = buddy.name.casefold()
        current = self._buddy_tasks.get(key)
        if current is not None and not current.done():
            return
        self._cancel_admission(key)
        main, entries = self.entry, self.entries

        async def decide() -> None:
            try:
                evidence = await admitted_exchange(buddy, main, entries, turn)
                if (
                    evidence and self._buddy_admission_tasks.get(key) is task
                    and not activity.closing and not activity.closed
                ):
                    self._buddy_admission_tasks.pop(key)
                    respond(buddy, evidence)
            finally:
                if self._buddy_admission_tasks.get(key) is task:
                    self._buddy_admission_tasks.pop(key)

        task = activity.ensure_loop().create_task(decide())
        self._buddy_admission_tasks[key] = task
        activity.side_tasks.add(task)
        task.add_done_callback(activity.side_tasks.discard)

    def _cancel_admission(self, key: str) -> None:
        task = self._buddy_admission_tasks.pop(key, None)
        if task is not None:
            task.cancel()

    def _load_buddy_turns(self, key: str) -> list[BuddyTurn]:
        if key not in self._buddy_turns:
            persistence = self._state.binding.persistence
            store = getattr(persistence, "store", None)
            self._buddy_turns[key] = (
                agent_buddy_store.read_buddy_turns(store, self.session_id, key)
                if store is not None and persistence.persisted else []
            )
        return self._buddy_turns[key]

    def list_buddy_sessions(self) -> list[dict]:
        store = getattr(self._state.binding.persistence, "store", None)
        return agent_buddy_store.list_buddy_sessions(store, self.cwd) if store else []

    def preview_buddy(self, buddy_id: str) -> agent_buddy_store.BuddyPreview:
        self.check_switch_allowed()
        store = getattr(self._state.binding.persistence, "store", None)
        if store is None:
            raise SnowError("session_unavailable", "Buddy history is unavailable here.")
        return agent_buddy_store.preview_buddy(store, self.cwd, buddy_id)

    def fork_buddy(self, preview: agent_buddy_store.BuddyPreview) -> str:
        self.check_switch_allowed()
        store = getattr(self._state.binding.persistence, "store", None)
        if store is None:
            raise SnowError("session_unavailable", "Buddy history is unavailable here.")
        return agent_buddy_store.fork_buddy(store, self.cwd, preview)

    def _record_buddy_turn(
        self, buddy: BuddyConfig, turn: BuddyTurn, *, automatic: bool, question: str,
        model_id: str, thinking: ThinkingChoice | None, reply: str,
    ) -> None:
        self._buddy_turns[buddy.name.casefold()].append(turn)
        save = getattr(self._state.binding.persistence, "save_buddy_turn", None)
        if save is not None:
            try:
                session = self._state.binding.session
                save(
                    buddy.name, turn, question=None if automatic else question,
                    reply=reply, model_id=model_id, thinking=thinking,
                    live_count=len(getattr(session, "conversation_history", ())),
                )
            except (SnowError, OSError, sqlite3.Error):
                self._events.emit_sync(RuntimeNote(
                    self.session_id, "Could not save Buddy history. This reply is in memory only.",
                    level="error",
                ))

    def ask_buddy(
        self, buddy: BuddyConfig, question: str, observer: RuntimeObserver, *,
        automatic: bool = False,
    ) -> asyncio.Task[RuntimeOutcome]:
        """Run the configured role in a private session, with its own tools and history."""
        activity = self._state.activity
        if (
            not self.capabilities.interactive or activity.closing or activity.closed
            or activity.phase == "switching"
        ):
            raise SnowError("runtime_unavailable", "Buddies need an active chat.")
        key = buddy.name.casefold()
        if not question.strip():
            raise SnowError("invalid_task_input", "A Buddy question is required.")
        self._cancel_admission(key)
        current = self._buddy_tasks.get(key)
        if current is not None and not current.done():
            raise SnowError("buddy_busy", f"Buddy {buddy.name} is already responding.")
        model = self.entry
        if buddy.model and buddy.model != model.id:
            selected = next((item for item in self.entries if item.id == buddy.model), None)
            if selected is None:
                raise SnowError("model_not_found", f"Buddy model {buddy.model!r} is unavailable.")
            model = selected
        thinking = side_thinking(
            self._state.binding, model,
            buddy_thinking(model, buddy.thinking) if buddy.model else None,
        )
        binding = self._state.binding
        parent_id = binding.session_id
        main = tuple(getattr(binding.session, "conversation_history", ()))
        count = min(len(main), getattr(binding.persistence, "message_count", len(main)))
        policy = EvidencePolicy(read_api_key(binding.entry))
        # A direct question can refer to the ongoing main request. Only
        # committed messages have stable line numbers and survive rollback.
        live = () if automatic else main_references(main, policy, count, pending=True)
        turns = self._load_buddy_turns(key)
        cursor = turns[-1].main_count if turns else 0

        store = getattr(binding.persistence, "store", None)
        child = self._buddy_runtimes.get(key)
        if child is not None and (
            child.runtime.entry != model or child.runtime.mode != self.mode
            or child.runtime.thinking != thinking
            or child.buddy != buddy
            or child.policy != policy or live
            or (count != cursor and not hasattr(child.session, "extend_reference_history"))
        ):
            child.runtime.close_sync()
            self._buddy_runtimes.pop(key, None)
            child = None
        if child is None or child.runtime.closed:
            lookup = (
                BuddyHistoryView(store, parent_id, count) if store and parent_id else None
            )
            spec = side_spec(
                binding, self.config_path, self._state.session_factory, "",
                model=model, allowed_tools=frozenset(buddy.tools), prompt=buddy.prompt,
                thinking=thinking,
                initial_history=buddy_history(main[:count], turns, policy) + live, lookup=lookup,
            )
            opened = open_runtime_session(spec)
            child = _BuddyChild(
                AgentRuntime(spec, assembled=opened), opened.session, buddy, lookup, policy,
            )
            self._buddy_runtimes[key] = child
        elif count != cursor:
            if child.lookup is not None:
                child.lookup.count = count
            child.session.extend_reference_history(
                main_references(main, policy, cursor, count)
            )

        session = child.session
        start = len(getattr(session, "conversation_history", ()))
        prompt = question
        if automatic:
            prompt = "Buddy automatic follow-up: explain the latest main assistant reply."
            if not main:
                prompt += "\n[Main chat · reference only]\n" + question

        async def run() -> RuntimeOutcome:
            unsubscribe = child.runtime.subscribe(observer)
            outcome = None
            try:
                child.runtime.submit(prompt, resolve_skill=False)
                outcome = await child.runtime.wait_for_completion()
                if outcome.ok and parent_id == self.session_id:
                    history = getattr(session, "conversation_history", None)
                    delta = tuple(history[start:]) if history is not None else (
                        neutral_user_message(prompt),
                        NeutralMessage("assistant", (TextPart(outcome.reply),)),
                    )
                    self._record_buddy_turn(
                        buddy, BuddyTurn(count, delta), automatic=automatic, question=question,
                        model_id=model.id, thinking=thinking, reply=outcome.reply,
                    )
                return outcome
            finally:
                unsubscribe()
                # A cancelled waiter or failed request can leave Bash running.
                # Explicit teardown takes ownership by removing the child first.
                discard = live or outcome is None or (
                    not outcome.ok and (child.runtime.has_background_work or cursor != count)
                )
                if discard and self._buddy_runtimes.get(key) is child:
                    self._buddy_runtimes.pop(key)
                    await child.runtime.close()

        task = activity.ensure_loop().create_task(run())
        self._buddy_tasks[key] = task
        activity.side_tasks.add(task)
        task.add_done_callback(activity.side_tasks.discard)
        return task

    async def close_buddy(self, name: str) -> None:
        key = name.casefold()
        self._cancel_admission(key)
        task = self._buddy_tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        child = self._buddy_runtimes.pop(key, None)
        if child is not None:
            await child.runtime.close()

    async def _close_all_buddies(self) -> None:
        for task in tuple(self._buddy_admission_tasks.values()):
            task.cancel()
        self._buddy_admission_tasks.clear()
        for name in tuple(self._buddy_runtimes):
            await self.close_buddy(name)

    def _close_all_buddies_sync(self) -> None:
        for task in tuple(self._buddy_admission_tasks.values()):
            task.cancel()
        self._buddy_admission_tasks.clear()
        for task in tuple(self._buddy_tasks.values()):
            if not task.done():
                task.cancel()
        for child in tuple(self._buddy_runtimes.values()):
            child.runtime.stop()
            child.runtime.close_sync()
        self._buddy_tasks.clear()
        self._buddy_runtimes.clear()
        self._buddy_turns.clear()

    def promote(self, *, latest: bool = False) -> InboxItem | None:
        activity = self._state.activity
        if activity.closed or activity.closing:
            return None
        if latest:
            queued = self._state.inputs.inbox.pending_queues
            item = (
                self._state.inputs.inbox.promote_to_steer(queued[-1].id) if queued else None
            )
        else:
            item = self._state.inputs.inbox.promote_oldest_queue()
        if item is not None:
            if self.request_paused:
                self._state.inputs.inbox_paused = False
                self._state.inputs.notifications_paused = False
            log_event(
                "agent_inbox_promoted",
                pending_steers=len(self._state.inputs.inbox.pending_steers),
                pending_queues=len(self._state.inputs.inbox.pending_queues),
            )
            self._turn_loop.pump()
        return item

    def recall(self) -> InboxItem | None:
        item = self._state.inputs.inbox.recall_latest()
        if item is not None:
            if not self._state.inputs.inbox and not self.turn_running:
                self._state.inputs.inbox_paused = False
            log_event(
                "agent_inbox_recalled",
                pending_steers=len(self._state.inputs.inbox.pending_steers),
                pending_queues=len(self._state.inputs.inbox.pending_queues),
            )
            self._emit_state()
        return item

    def recall_text(self) -> str | None:
        steering = self._goals.recall_steering()
        if steering is not None:
            return steering
        item = self.recall()
        return item.text if item is not None else None

    def resume_inbox(self) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or self.turn_running:
            return
        has_bg = self._state.binding.has_pending_background()
        if (self._state.inputs.inbox_paused and self._state.inputs.inbox) or (
            self._state.inputs.notifications_paused and has_bg
        ):
            self._state.inputs.inbox_paused = False
            self._state.inputs.notifications_paused = False
            self._turn_loop.pump()

    def clear_outcome(self) -> None:
        self._state.view.last_outcome = ""

    # ---- stop, recovery & compaction -----------------------------------------------

    def stop(self) -> None:
        activity = self._state.activity
        binding = self._state.binding
        if activity.closed:
            return
        if self.goal_running:
            if activity.stopping:
                return
            activity.stopping = True
            assert self._state.goal.runner is not None
            self._state.goal.runner.request_pause(STOP_USER_INTERRUPTED)
            self._emit_state()
            return
        if (
            not self.capabilities.interactive
            and not self.turn_running
            and binding.has_background_work()
        ):
            self._state.task.wait_cancelled = True
            self._state.inputs.inbox_paused = True
            self._state.inputs.notifications_paused = True
            cancel = getattr(binding.session, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._emit_state()
            return
        if activity.stopping or not (self.turn_running or self.has_running_subagents):
            return
        activity.stopping = self.turn_running
        self._state.inputs.inbox_paused = True
        if self.has_running_subagents:
            self._state.inputs.notifications_paused = True
        cancel = getattr(binding.session, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        self._emit_state()

    def stop_for_exit(self) -> None:
        """Stop the running turn, preserving a pending request across the cancel."""
        if self.turn_running:
            if self.pending_request is not None and self._state.binding.persistence is not None:
                self._state.binding.persistence.preserve_pending_on_cancel = True
            self.stop()

    def retry_request(self, *, automatic: bool = False) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing:
            return
        pending = self.pending_request
        if pending is None or self.turn_running:
            if automatic:
                return
            raise SnowError(
                "model_recovery_not_found",
                "The session has no pending model request.",
                next_steps=("Pass a prompt to start a new turn.",),
                details={"session_id": self.session_id} if self.session_id else {},
            )
        if automatic and not pending.recovery.waiting:
            self._emit_state()
            return
        if pending.owner == "goal" and self._state.goal.machine is not None:
            self.resume_goal()
            return
        if not self.capabilities.interactive:
            self._state.task.reset("turn", self._state.goal)
        self._state.inputs.inbox_paused = False
        self._state.inputs.notifications_paused = False
        self._turn_loop.launch(
            TurnInput(
                user_text=pending.user_text,
                model_text=None,
                resume=True,
                owner="turn",
                source="resume",
            ),
        )

    def cancel_request(self) -> None:
        if self.pending_request is None:
            raise SnowError("model_recovery_not_found", "No pending model request to cancel.")
        if self.turn_running:
            self.stop()
            return
        self._state.binding.persistence.save_pending(None)
        self._state.inputs.inbox_paused = True
        self._state.view.last_outcome = "cancelled"
        self._emit_state()

    def start_compaction(self) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or activity.phase == "switching":
            raise SnowError("invalid_arguments", "Cannot compact while closing or switching.")
        if self.goal_running:
            raise SnowError("turn_in_progress", "Pause the running goal before using /compact.")
        if self.turn_running:
            raise SnowError(
                "turn_in_progress", "Wait for the active turn to finish before /compact."
            )
        if self.pending_request is not None:
            raise SnowError(
                "model_recovery_pending", "Pending model request. Use /retry or /retry cancel."
            )
        run_id = activity.begin("compacting", self._state.view)
        self._emit_state()
        activity.launch_task(self._turn_loop.compact(run_id, activity.generation))

    # ---- mode, interaction & model control -----------------------------------------

    def set_mode(self, mode: str, *, during_turn: bool = False) -> None:
        if mode == PLAN and not self.capabilities.plan_mode:
            raise SnowError(
                "invalid_arguments",
                "Plan mode is only available in interactive chat sessions.",
            )
        if not during_turn and (self.turn_running or self.has_running_subagents):
            raise SnowError("turn_in_progress", "Finish or stop the turn before switching modes.")
        switch = getattr(self._state.binding.session, "set_mode", None)
        if callable(switch):
            switch(mode, during_turn=during_turn)
        else:
            self._set_tools_mode(mode)
        self._events.emit_sync(ModeChanged(self.session_id, self.mode, during_turn=during_turn))
        self._emit_state()

    def respond_interaction(self, request_id: int, result: dict[str, Any] | None) -> bool:
        channel = self._state.binding.interaction_channel
        if self._state.activity.closed or self._state.activity.closing or channel is None:
            return False
        pending = channel.pending
        if pending is None or pending.id != request_id:
            return False

        raw = result if isinstance(result, dict) else {}
        switched_to_auto = False
        if pending.tool == QUESTION_TOOL:
            normalized: dict[str, Any] = {"answers": list(raw.get("answers") or [])}
        elif pending.tool == ENTER_WORKTREE_TOOL:
            normalized = self._worktree.handle_interaction(pending, raw)
        else:
            decision = raw.get("decision", "revise")
            if decision == "execute":
                normalized = {"decision": "execute"}
                self.set_mode(AUTO, during_turn=True)
                switched_to_auto = True
            elif decision == "save":
                path = raw.get("path")
                if isinstance(path, str) and path.strip():
                    normalized = {"decision": "save", "path": path.strip()}
                    self.set_mode(AUTO, during_turn=True)
                    switched_to_auto = True
                else:
                    normalized = {"decision": "revise"}
            else:
                feedback = raw.get("feedback")
                normalized = {"decision": "revise"}
                if isinstance(feedback, str) and feedback:
                    normalized["feedback"] = feedback

        self._state.view.pending_interaction = None
        accepted = channel.respond(request_id, normalized)
        if accepted:
            self._events.emit_sync(
                InteractionResolved(
                    self.session_id,
                    request_id,
                    pending.tool,
                    normalized,
                    switched_to_auto=switched_to_auto,
                )
            )
        self._emit_state()
        return accepted

    def switch_model(
        self,
        entry: ModelEntry,
        thinking: ThinkingChoice | None = None,
        *,
        remember_default: bool | None = None,
        entries: tuple[ModelEntry, ...] | None = None,
    ) -> ModelSwitchResult:
        return self._switcher.switch_model(
            entry, thinking, remember_default=remember_default, entries=entries
        )

    def update_entries(self, entries: tuple[ModelEntry, ...]) -> None:
        self._state.catalog.entries = tuple(entries)

    # ---- goal control --------------------------------------------------------------

    def start_goal(self, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        self._goals.start(objective, criteria, budget)

    def pause_goal(self) -> None:
        self._goals.pause()

    def resume_goal(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
        steering: tuple[str, ...] = (),
    ) -> None:
        self._goals.resume(
            max_rounds=max_rounds,
            max_stalls=max_stalls,
            max_duration_seconds=max_duration_seconds,
            steering=steering,
        )

    def clear_goal(self) -> None:
        self._goals.clear()

    def enqueue_goal_steering(self, text: str) -> None:
        self._goals.enqueue_steering(text)

    def recall_goal_steering(self) -> str | None:
        return self._goals.recall_steering()

    def goal_interruption_error(self) -> SnowError:
        return self._goals.interruption_error()

    # ---- background inspection & control -------------------------------------------

    def background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self._state.binding.background_manager()
        return mgr.all_commands(include_output=include_output) if mgr is not None else ()

    def running_background_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        mgr = self._state.binding.background_manager()
        return mgr.running_commands(include_output=include_output) if mgr is not None else ()

    def get_background_command(
        self, command_id: str, *, include_output: bool = True
    ) -> BackgroundCommandInfo | None:
        mgr = self._state.binding.background_manager()
        return mgr.get_command(command_id, include_output=include_output) if mgr else None

    def stop_background_command(
        self, command_id: str, *, by_user: bool = True
    ) -> BackgroundCommandInfo | None:
        mgr = self._state.binding.background_manager()
        if mgr is None:
            return None
        info = mgr.stop_command(command_id, by_user=by_user)
        self._emit_state()
        return info

    def stop_all_background_commands(self, *, by_user: bool = True) -> int:
        mgr = self._state.binding.background_manager()
        if mgr is None:
            return 0
        running = mgr.running_commands(include_output=False)
        for item in running:
            mgr.stop_command(item.command_id, by_user=by_user)
        if running:
            self._emit_state()
        return len(running)

    # ---- session switching & closing -----------------------------------------------

    def check_switch_allowed(self, action: str = "switch sessions") -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or activity.phase == "switching":
            raise SnowError(
                "session_switch_blocked",
                f"Cannot {action} while the runtime is switching or closing.",
            )
        if self.turn_running or self._state.inputs.inbox.has_pending:
            raise SnowError(
                "session_switch_blocked",
                f"Stop the turn (ctrl+c) and recall pending messages (↑) before you {action}.",
            )

    async def switch_to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
    ) -> SessionInfo:
        return await self._switcher.to_new(workspace=workspace, tools=tools, kind=kind)

    def request_switch_to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        return self._switcher.request_to_new(
            workspace=workspace, tools=tools, kind=kind, on_done=on_done
        )

    async def switch_to_resumed(
        self, target_session_id: str, *, config: ModelsConfig | None = None
    ) -> SessionInfo:
        return await self._switcher.to_resumed(target_session_id, config=config)

    def request_switch_to_resumed(
        self,
        target_session_id: str,
        *,
        config: ModelsConfig | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        return self._switcher.request_to_resumed(
            target_session_id, config=config, on_done=on_done
        )

    def enter_worktree(
        self, name: str | None = None, *, base_ref: str | None = None
    ) -> EnsuredWorktree:
        return self._worktree.enter_worktree(name, base_ref=base_ref)

    def exit_worktree(self, *, remove: bool = False) -> dict[str, Any]:
        return self._worktree.exit_worktree(remove=remove)

    def save_turn_transcript(
        self,
        session_id: str,
        turn_no: int,
        rendered: str,
        *,
        generation: int | None = None,
    ) -> bool:
        binding = self._state.binding
        if self._state.activity.closed or binding.persistence is None:
            return False
        if generation is not None and generation != self._state.activity.generation:
            return False
        if session_id != self.session_id:
            return False
        store = getattr(binding.persistence, "store", None)
        if store is None:
            return False
        try:
            store.update_turn_transcript(session_id, turn_no, rendered)
        except (OSError, SnowError, sqlite3.Error) as err:
            self._events.emit_sync(
                RuntimeNote(
                    session_id,
                    "session persist failed: chat view could not be saved.",
                    level="error",
                    error=err if isinstance(err, SnowError) else None,
                )
            )
            return False
        return True

    async def close(self) -> None:
        activity = self._state.activity
        binding = self._state.binding
        if activity.closed:
            return
        activity.closing = True
        activity.phase = "closing"
        activity.invalidate()
        binding.unsubscribe_background()
        binding.unbind_interaction(cancel=True)
        self._state.view.pending_interaction = None

        active_task = activity.active_task
        if self.turn_running:
            if self.pending_request is not None and binding.persistence is not None:
                binding.persistence.preserve_pending_on_cancel = True
            self.stop()
        if active_task is not None and not active_task.done():
            try:
                await active_task
            except BaseException:
                pass
        activity.active_run = None
        activity.active_task = None
        self._state.goal.clear()

        await self._close_all_buddies()
        await self._close_children()
        self._terminate_all_background(reset=False)
        if binding.owns_tools and binding.tools is not None:
            close_tools = getattr(binding.tools, "close", None)
            if callable(close_tools):
                close_tools()
        if binding.persistence is not None:
            close_persist = getattr(binding.persistence, "close", None)
            if callable(close_persist):
                close_persist()

        activity.closed = True
        activity.phase = "closed"
        activity.wake()

    def close_sync(self) -> None:
        activity = self._state.activity
        binding = self._state.binding
        if activity.closed:
            return
        activity.closing = True
        activity.phase = "closing"
        activity.invalidate()
        binding.unsubscribe_background()
        binding.unbind_interaction(cancel=True)
        self._state.view.pending_interaction = None
        for task in tuple(activity.side_tasks):
            task.cancel()
        self._close_all_buddies_sync()
        self._terminate_all_background(reset=False)
        if binding.owns_tools and binding.tools is not None:
            close_tools = getattr(binding.tools, "close", None)
            if callable(close_tools):
                close_tools()
        if binding.persistence is not None:
            close_persist = getattr(binding.persistence, "close", None)
            if callable(close_persist):
                close_persist()
        activity.closed = True
        activity.phase = "closed"

    # ---- one-shot completion waiting -----------------------------------------------

    async def wait_for_completion(self) -> RuntimeOutcome:
        activity = self._state.activity
        activity.ensure_loop()
        assert activity.wake_event is not None
        while True:
            if activity.active_run is None and not activity.pump_scheduled:
                self._turn_loop.pump()
            outcome = evaluate_completion(
                binding=self._state.binding,
                activity=activity,
                inputs=self._state.inputs,
                view=self._state.view,
                goal=self._state.goal,
                task=self._state.task,
            )
            if outcome is not None:
                await self._events.emit(TaskCompleted(outcome))
                return outcome
            if activity.closed:
                return RuntimeOutcome(
                    ok=False,
                    session_id=self.session_id,
                    entry=self.entry,
                    reply=self._state.task.reply,
                    files=tuple(self._state.task.files),
                    usage=self._current_usage(),
                    model_fallback_from=self.info.model_fallback_from,
                )
            activity.wake_event.clear()
            await activity.wake_event.wait()

    # ---- internal helpers shared with the runtime components ------------------------

    def _current_usage(self) -> ContextUsageSnapshot | None:
        if self._state.view.usage_snapshot is not None:
            return self._state.view.usage_snapshot
        return getattr(self._state.binding.session, "usage_snapshot", None)

    def _on_bg_thread_event(self, generation: int, kind: str, payload: Any) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or generation != activity.generation:
            return
        loop = activity.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(
                    self._turn_loop.handle_background_event, generation, kind, payload
                )
                return
            except RuntimeError:
                pass
        self._turn_loop.handle_background_event(generation, kind, payload)

    def _on_interaction_thread_request(
        self, generation: int, request: InteractionRequest
    ) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or generation != activity.generation:
            raise RuntimeError("The runtime is closing.")
        loop = activity.loop
        if loop is None or loop.is_closed():
            raise RuntimeError("The runtime has no active event loop.")
        loop.call_soon_threadsafe(self._dispatch_interaction, generation, request)

    def _dispatch_interaction(self, generation: int, request: InteractionRequest) -> None:
        activity = self._state.activity
        if activity.closed or activity.closing or generation != activity.generation:
            channel = self._state.binding.interaction_channel
            if channel is not None:
                channel.cancel()
            return
        self._state.view.pending_interaction = request
        self._events.emit_sync(InteractionRequested(self.session_id, request))
        self._emit_state()

    def _set_tools_mode(self, mode: str) -> None:
        set_mode = getattr(self._state.binding.tools, "set_mode", None)
        if callable(set_mode):
            set_mode(mode)

    def _terminate_all_background(self, *, reset: bool) -> None:
        mgr = self._state.binding.background_manager()
        if mgr is not None:
            mgr.terminate_all(reset=reset)

    async def _close_children(self) -> None:
        tasks = tuple(self._state.activity.side_tasks)
        for task in tasks:
            if not getattr(task, "cancelling", lambda: False)():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        close = getattr(self._state.binding.session, "close_subagents", None)
        if callable(close):
            await close()


__all__ = ["AgentRuntime", "RuntimeObserver"]
