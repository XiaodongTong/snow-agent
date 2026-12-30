"""Goal lifecycle, runner wiring and worker-turn streaming for one runtime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal

from ...agent_background import BackgroundDelivery
from ...agent_events import TurnEvent
from ...agent_goal import (
    STOP_TURN_FAILED,
    STOP_USER_INTERRUPTED,
    STOP_USER_PAUSED,
    GoalBudget,
    GoalCheckStarted,
    GoalCriteria,
    GoalEvent,
    GoalRoundStarted,
    GoalStateChanged,
    GoalStateMachine,
    GoalWorkerEvent,
)
from ...agent_goal_verify import GoalRunner
from ...agent_models import ModelEntry, ModelsConfig, read_api_key, select_model
from ...agent_plan import PLAN
from ...errors import SnowError
from ..context import (
    ActivityState,
    EventHub,
    GoalState,
    InputState,
    ModelCatalog,
    RuntimeCapabilities,
    SessionBinding,
    TaskAccumulator,
    TurnView,
)
from ..events import GoalEventObserved, RuntimeNote, TurnEnded
from ..loop.driver import TurnLoop
from ..loop.single_turn import (
    TurnInput,
    TurnOutcomeSlot,
    stream_single_turn,
)
from ..session.assembly import build_reviewer_session
from ..state import TurnSource
from .errors import goal_stop_error


class GoalDriver:
    """Validate, launch, steer and tear down the runtime's Goal loop."""

    def __init__(
        self,
        *,
        binding: SessionBinding,
        activity: ActivityState,
        inputs: InputState,
        view: TurnView,
        goal: GoalState,
        task: TaskAccumulator,
        catalog: ModelCatalog,
        events: EventHub,
        capabilities: RuntimeCapabilities,
        reviewer_session_factory: Callable[..., Any] | None,
        loop: TurnLoop,
        emit_state: Callable[[], None],
    ) -> None:
        self.binding = binding
        self.activity = activity
        self.inputs = inputs
        self.view = view
        self.goal = goal
        self.task = task
        self.catalog = catalog
        self.events = events
        self.capabilities = capabilities
        self.reviewer_session_factory = reviewer_session_factory
        self.loop = loop
        self.emit_state = emit_state

    def start(self, objective: str, criteria: GoalCriteria, budget: GoalBudget) -> None:
        """Validate and start a new Goal loop on the runtime."""
        if self.activity.closed or self.activity.closing or self.activity.phase == "switching":
            raise SnowError("invalid_arguments", "Cannot start a goal while closing or switching.")
        if not isinstance(objective, str) or not objective.strip():
            raise SnowError(
                "invalid_arguments",
                "The goal objective is empty.",
                next_steps=("Provide a non-empty goal objective.",),
            )
        if self.goal.machine is not None and self.goal.machine.status in (
            "working",
            "verifying",
            "paused",
        ):
            raise SnowError(
                "invalid_arguments",
                "A goal is already active; check its status, pause or clear it first.",
                next_steps=("/goal status · /goal pause · /goal clear",),
            )
        if self.activity.turn_running:
            raise SnowError(
                "turn_in_progress",
                "A turn is running; stop it (ctrl+c) before starting a goal.",
            )
        if self.binding.pending_request is not None:
            self.binding.persistence.require_no_pending()
        self._refuse_goal_in_plan("starting")
        reviewer_factory = self.resolve_reviewer_factory(
            criteria=criteria,
            current_entry=self.binding.entry,
            entries=self.catalog.entries,
            config_path=self.catalog.config_path,
            default_model_id=self.catalog.default_model_id,
            root=self.binding.cwd,
            interactive=self.capabilities.interactive,
        )
        machine = GoalStateMachine(objective=objective, criteria=criteria, budget=budget)
        self.goal.machine = machine
        self.goal.check_progress = None
        if not self.capabilities.interactive:
            self.task.reset("goal", self.goal)
        machine.start()
        self.launch_goal_run("round", reviewer_factory=reviewer_factory)

    def pause(self) -> None:
        """Request pausing the runtime's running goal."""
        if not self.goal.running:
            raise SnowError("invalid_arguments", "No running goal to pause.")
        self.activity.stopping = True
        assert self.goal.runner is not None
        if self.binding.pending_request is not None and self.binding.persistence is not None:
            self.binding.persistence.preserve_pending_on_cancel = True
        self.goal.runner.request_pause(STOP_USER_PAUSED)
        self.emit_state()

    def resume(
        self,
        *,
        max_rounds: int | None = None,
        max_stalls: int | None = None,
        max_duration_seconds: float | None = None,
        steering: tuple[str, ...] = (),
    ) -> None:
        """Resume the paused goal, optionally extending budgets or adding steering."""
        machine = self.goal.machine
        if machine is None or machine.status != "paused":
            raise SnowError("invalid_arguments", "No paused goal to resume.")
        if self.activity.turn_running:
            raise SnowError(
                "turn_in_progress",
                "A manual turn is running; wait for it to finish before resuming.",
            )
        if self.binding.pending_request is not None and self._pending_goal_prompt() is None:
            self.binding.persistence.require_no_pending()
        self._refuse_goal_in_plan("resuming")
        if steering:
            machine.add_steering(steering)
            machine.intervened_while_paused = True
        mode = machine.resume(
            max_rounds=max_rounds,
            max_stalls=max_stalls,
            max_duration_seconds=max_duration_seconds,
        )
        reviewer_factory = self.resolve_reviewer_factory(
            criteria=machine.criteria,
            current_entry=self.binding.entry,
            entries=self.catalog.entries,
            config_path=self.catalog.config_path,
            default_model_id=self.catalog.default_model_id,
            root=self.binding.cwd,
            interactive=self.capabilities.interactive,
        )
        self.launch_goal_run(mode, reviewer_factory=reviewer_factory)

    def clear(self) -> None:
        """Drop a paused or terminal goal from the runtime."""
        if self.goal.machine is None:
            raise SnowError("invalid_arguments", "There is no goal to clear.")
        if self.goal.machine.status in ("working", "verifying"):
            raise SnowError(
                "invalid_arguments",
                "The goal is still running; pause it (ctrl+c or /goal pause) first.",
            )
        self.goal.clear()
        self.emit_state()

    def enqueue_steering(self, text: str) -> None:
        if self.goal.machine is None or not self.goal.running:
            raise SnowError("invalid_arguments", "No running goal to steer.")
        self.goal.machine.add_steering((text,))
        self.emit_state()

    def recall_steering(self) -> str | None:
        machine = self.goal.machine
        if machine is None or not machine.pending_steering:
            return None
        text = machine.pending_steering.pop()
        self.emit_state()
        return text

    def resolve_reviewer_factory(
        self,
        *,
        criteria: GoalCriteria,
        current_entry: ModelEntry,
        entries: tuple[ModelEntry, ...],
        config_path: Path | None,
        default_model_id: str | None,
        root: Path,
        interactive: bool,
    ) -> Callable[[], tuple[Any, str]] | None:
        """Resolve the isolated reviewer factory for one goal run."""
        if not criteria.reviewer:
            return None
        reviewer_model = criteria.reviewer_model_id
        reviewer_entry = current_entry
        if reviewer_model:
            if interactive:
                def _reject() -> tuple[Any, str]:
                    raise SnowError(
                        "invalid_arguments",
                        "/goal does not support a custom reviewer model; use the"
                        " current session model.",
                    )

                return _reject
            config = ModelsConfig(
                entries=entries,
                default_id=default_model_id,
                config_path=config_path or Path("models.yaml"),
            )
            reviewer_entry = select_model(config, reviewer_model)

        def _factory() -> tuple[Any, str]:
            return build_reviewer_session(
                reviewer_entry, root, factory=self.reviewer_session_factory
            )

        return _factory

    def interruption_error(self) -> SnowError:
        """Map SIGINT during a goal to the non-interactive cancellation error."""
        machine = self.goal.machine
        if machine is not None and machine.status in ("working", "verifying"):
            machine.pause(STOP_USER_INTERRUPTED)
        if machine is not None:
            return goal_stop_error(
                machine,
                self.binding.session_id,
                self.task.files,
                code="goal_cancelled",
                runner=self.goal.last_runner,
            )
        return SnowError(
            "goal_cancelled",
            "The goal loop was interrupted before finishing.",
            details={"session_id": self.binding.session_id},
        )

    def _refuse_goal_in_plan(self, action: str) -> None:
        if self.binding.mode == PLAN:
            raise SnowError(
                "invalid_arguments",
                f"Plan mode is read-only: {action} a goal changes the workspace and runs"
                " check commands.",
                next_steps=("Press shift+tab to switch to Auto mode first.",),
            )

    def _pending_goal_prompt(self) -> str | None:
        pending = self.binding.pending_request
        return pending.user_text if pending is not None and pending.owner == "goal" else None

    def launch_goal_run(
        self,
        mode: str,
        *,
        reviewer_factory: Callable[[], tuple[Any, str]] | None,
    ) -> None:
        """Create a :class:`GoalRunner` wired to the runtime and launch its driver task."""
        machine = self.goal.machine
        assert machine is not None
        try:
            api_key = read_api_key(self.binding.entry)
        except SnowError as err:
            if not self.capabilities.interactive:
                self.goal.machine = None
                raise
            machine.pause(STOP_TURN_FAILED)
            self.events.emit_sync(
                RuntimeNote(
                    self.binding.session_id,
                    f"goal stopped [{err.code}]: {err.message}",
                    level="error",
                    error=err,
                )
            )
            self.emit_state()
            return

        self.inputs.inbox_paused = False
        run_id = self.activity.begin("goal_working", self.view)
        self.emit_state()
        gen = self.activity.generation
        runner_holder: list[GoalRunner] = []

        def _worker_turn(
            prompt: str,
            key: str,
            *,
            initial_notifications: tuple[BackgroundDelivery, ...] = (),
        ) -> AsyncIterator[TurnEvent]:
            return self._stream_goal_worker_turn(
                run_id, gen, prompt, key, initial_notifications=initial_notifications
            )

        def _pop_for_goal() -> BackgroundDelivery | None:
            if not runner_holder or self.goal.runner is not runner_holder[0]:
                return None
            mgr = self.binding.background_manager()
            return mgr.pop_next_delivery() if mgr is not None else None

        async def _wait_for_goal(
            *, cancel_event: asyncio.Event | None = None, timeout: float | None = None
        ) -> bool:
            mgr = self.binding.background_manager()
            if mgr is None:
                return False
            return bool(await mgr.wait_for_change(cancel_event=cancel_event, timeout=timeout))

        runner = GoalRunner(
            machine=machine,
            worker_session=self.binding.session,
            worker_api_key=api_key,
            workspace_root=self.binding.cwd,
            reviewer_factory=reviewer_factory,
            persist_turn=None,
            worker_turn=_worker_turn,
            pending_prompt=self._pending_goal_prompt,
            pop_background_delivery=_pop_for_goal,
            wait_background_change=_wait_for_goal,
            has_background_work=self.binding.has_background_work,
            has_pending_background=self.binding.has_pending_background,
        )
        runner_holder.append(runner)
        self.goal.runner = runner
        self.goal.last_runner = runner
        self.activity.launch_task(self._drive_goal(run_id, gen, runner, mode))

    async def _stream_goal_worker_turn(
        self,
        run_id: int,
        generation: int,
        prompt: str,
        api_key: str,
        *,
        initial_notifications: tuple[BackgroundDelivery, ...] = (),
    ) -> AsyncIterator[TurnEvent]:
        pending = self.binding.pending_request
        resume = pending is not None and not initial_notifications
        source: TurnSource = "background" if initial_notifications else "goal"
        turn = TurnInput(
            user_text=prompt,
            model_text=prompt,
            initial_notifications=initial_notifications,
            resume=resume,
            owner="goal",
            source=source,
        )
        self.loop.start_turn(turn)
        slot = TurnOutcomeSlot()
        async for event, _pause in stream_single_turn(
            session=self.binding.session,
            entry=self.binding.entry,
            thinking=self.binding.thinking,
            persistence=self.binding.persistence,
            turn=turn,
            is_active=lambda: self.activity.is_active(run_id, generation),
            is_stopping=lambda: False,
            has_pending_inbox=lambda: False,
            requeue_unclaimed=self.loop.requeue_unclaimed,
            on_committed=lambda stored, fin: self.loop.on_committed(
                run_id, generation, turn, stored, fin
            ),
            on_persist_failed=lambda err: self.loop.on_persist_failed(run_id, err),
            outcome_slot=slot,
            api_key_override=api_key,
        ):
            yield event
        self.task.record_worker(slot.result)

    async def _drive_goal(
        self, run_id: int, generation: int, runner: GoalRunner, mode: str
    ) -> None:
        try:
            async for event in runner.run(mode):
                if not self.activity.is_active(run_id, generation):
                    return
                await self._handle_goal_event(run_id, event)
        except Exception:  # noqa: BLE001 - runtime survives broken goal run cleanly
            if self.activity.is_active(run_id, generation):
                machine = self.goal.machine
                if machine is not None and machine.status in ("working", "verifying"):
                    machine.pause(STOP_TURN_FAILED)
                await self.events.emit(
                    RuntimeNote(
                        self.binding.session_id,
                        "goal failed unexpectedly; it is paused (/goal resume retries).",
                        level="error",
                    )
                )
                if machine is not None:
                    await self.events.emit(
                        GoalEventObserved(
                            self.binding.session_id, run_id, GoalStateChanged(machine.snapshot())
                        )
                    )
        finally:
            if self.activity.is_active(run_id, generation):
                self.goal.runner = None
                self.goal.check_progress = None
                machine = self.goal.machine
                goal_outcome: Literal["finished", "failed", "cancelled"] = (
                    "finished"
                    if machine is not None and machine.status == "achieved"
                    else "cancelled"
                )
                await self.events.emit(
                    TurnEnded(
                        session_id=self.binding.session_id,
                        run_id=run_id,
                        outcome=goal_outcome,
                        source="goal",
                    )
                )
            self.loop.finish(run_id, generation)

    async def _handle_goal_event(self, run_id: int, event: GoalEvent) -> None:
        if isinstance(event, GoalRoundStarted):
            self.activity.phase = "goal_working"
            self.activity.turn_started_at = time.monotonic()
            self.goal.check_progress = None
            self.view.stream_kind = None
            self.emit_state()
        elif isinstance(event, GoalCheckStarted):
            self.activity.phase = "goal_verifying"
            self.goal.check_progress = (event.index, event.total)
            self.emit_state()
        elif isinstance(event, GoalWorkerEvent):
            await self.loop.apply_event(run_id, event.event, pause_on_error=True)
        elif isinstance(event, GoalStateChanged):
            self.emit_state()
        await self.events.emit(GoalEventObserved(self.binding.session_id, run_id, event))


__all__ = [
    "GoalDriver",
]
