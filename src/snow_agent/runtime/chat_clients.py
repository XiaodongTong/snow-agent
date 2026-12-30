"""Full interactive subscribers of one session host, independent of terminal lifetime."""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from dataclasses import replace
from typing import Any

from ..core import agent_events as events
from ..core import agent_live as live
from ..core import agent_runtime as rt
from ..core.agent_buddies import buddy_by_name, load_active_buddies, load_buddies
from ..core.agent_models import load_models_config, select_model
from ..core.agent_notify import ChatNotifications
from ..core.chat_wire import COMMANDS, pack, unpack
from ..core.errors import SnowError


def _buddy_progress(event):
    """Only phase transitions and the final outcome belong on the chat stream."""
    if isinstance(event, rt.TaskCompleted):
        return event
    if isinstance(event, rt.TurnStarted):
        return replace(event, user_text="", background_delivery=None)
    if not isinstance(event, rt.TurnEventObserved):
        return None
    inner = event.event
    if isinstance(inner, (events.ThinkingDelta, events.TextDelta)):
        inner = type(inner)("")
    elif isinstance(inner, events.ToolCallStarted):
        inner = events.ToolCallStarted(inner.name, inner.call_id)
    elif isinstance(inner, events.ToolCallFinished):
        inner = events.ToolCallFinished(inner.name, inner.call_id, inner.ok)
    elif not isinstance(inner, (events.ModelRecoveryWait, events.TransportRetry)):
        return None
    return replace(event, event=inner)


class ChatClients:
    def __init__(self, runtime: rt.AgentRuntime, changed: asyncio.Event):
        self.runtime = runtime
        self.changed = changed
        self.writers: dict[asyncio.StreamWriter, bool] = {}
        self.notifications = ChatNotifications()
        self.replay: deque[bytes] = deque()
        self.tasks: set[asyncio.Task] = set()
        self.sides: dict[str, asyncio.Task] = {}
        self.side_starts: dict[str, dict] = {}
        self.side_progress: dict[str, rt.TurnEventObserved] = {}
        self.seq = self.size = 0
        self.truncated = False
        self.last_snapshot = None
        runtime.subscribe(self.observe)

    def publish(self, data: dict, *, remember: bool = False, notify: bool = False) -> None:
        self.seq += 1
        line = live.encode(dict(data, seq=self.seq))
        if len(line) >= live.MAX_LINE:
            notify = False
            line = live.encode(
                {
                    "seq": self.seq,
                    "event": pack(
                        rt.RuntimeNote(self.runtime.session_id, "Oversize event omitted.")
                    ),
                }
            )
        if remember:
            self.replay.append(line)
            self.size += len(line)
            while self.size > live.MAX_LINE // 2:
                self.size -= len(self.replay.popleft())
                self.truncated = True
        # Only the first eligible live subscriber gets the flag. Replay always
        # contains the original event, including for terminal Goal states.
        for writer, eligible in tuple(self.writers.items()):
            if writer.is_closing() or writer.transport.get_write_buffer_size() > live.MAX_LINE:
                writer.transport.abort()
                self.remove(writer)
            elif notify and eligible:
                marked = live.encode(dict(data, seq=self.seq, notify=True))
                writer.write(marked if len(marked) < live.MAX_LINE else line)
                notify = False
            else:
                writer.write(line)

    def observe(self, event: Any) -> None:
        if isinstance(event, rt.StateChanged):
            if event.snapshot == self.last_snapshot:
                return
            self.last_snapshot = event.snapshot
        if isinstance(event, (rt.TurnStarted, rt.TurnCommitted)) or (
            isinstance(event, rt.StateChanged)
            and event.snapshot.request_paused
            and event.snapshot.pending_request.recovery is None
        ):
            # A stopped turn is now replayed from its complete persisted delta.
            self.replay.clear()
            self.truncated = False
            self.size = 0
        remember = isinstance(
            event,
            (
                rt.TurnStarted,
                rt.TurnEventObserved,
                rt.GoalEventObserved,
                rt.SteersSettled,
                rt.RuntimeNote,
                rt.TurnPersistenceFailed,
            ),
        )
        notify = self.notifications.observe(event, goal_running=self.runtime.goal_running)
        self.publish({"event": pack(event)}, remember=remember, notify=notify)
        if isinstance(event, rt.TurnCommitted):
            # Admission belongs to the host: zero or several attached terminals
            # must produce the same single follow-up.
            active = load_active_buddies(self.runtime.cwd)
            for buddy in load_buddies() if active else ():
                if buddy.name.casefold() in active and buddy.on_main_reply:
                    task = self.runtime.follow_buddy(buddy, event, self.follow)
                    if task is not None:
                        self.track(task)

    def track(self, task: asyncio.Task) -> None:
        self.tasks.add(task)

        def done(completed):
            self.tasks.discard(completed)
            self.changed.set()

        task.add_done_callback(done)

    def follow(self, buddy, evidence: str) -> None:
        if buddy.name.casefold() in load_active_buddies(self.runtime.cwd):
            key = uuid.uuid4().hex
            self.start_side(key, buddy, evidence, automatic=True)

    def start_side(self, key, buddy, question, automatic=False):
        def observe(event):
            if buddy:
                event = _buddy_progress(event)
                if event is None:
                    return
                if isinstance(event, rt.TurnEventObserved):
                    if self.side_progress.get(key) == event:
                        return
                    self.side_progress[key] = event
                else:
                    self.side_progress.pop(key, None)
            self.publish({"side": key, "event": pack(event)})

        task = (
            self.runtime.ask_buddy(buddy, question, observe, automatic=automatic)
            if buddy
            else self.runtime.ask_side(question, observe)
        )
        self.side_starts[key] = {
            "started": key,
            "buddy": pack(buddy),
            "automatic": automatic,
            "question": "" if automatic else question,
        }
        self.publish(self.side_starts[key])
        self.sides[key] = task
        self.track(task)

        def finish(completed):
            self.sides.pop(key, None)
            self.side_starts.pop(key, None)
            self.side_progress.pop(key, None)
            self.publish(
                {
                    "side": key,
                    "done": True,
                    "cancelled": completed.cancelled(),
                    "failed": not completed.cancelled() and completed.exception() is not None,
                }
            )

        task.add_done_callback(finish)

    def attach(self, writer: asyncio.StreamWriter, *, notify: bool = False) -> None:
        runtime = self.runtime
        # Snapshot and replay cut are atomic with respect to runtime events.
        writer.write(
            live.encode(
                {
                    "snapshot": pack(runtime.snapshot()),
                    "info": pack(runtime.info),
                    "config": str(runtime.config_path.absolute()),
                    "through": self.seq,
                    "truncated": self.truncated,
                    "background": runtime.has_background_support,
                    "turn_elapsed": runtime.turn_elapsed,
                }
            )
        )
        writer.writelines(self.replay)
        for key, start in self.side_starts.items():
            writer.write(live.encode(start))
            if progress := self.side_progress.get(key):
                writer.write(live.encode({"side": key, "event": pack(progress)}))
        writer.write(live.encode({"ready": True}))
        self.writers[writer] = notify
        self.changed.set()

    def remove(self, writer):
        self.writers.pop(writer, None)
        self.changed.set()

    def stop_session(self):
        self.runtime.stop()
        for task in self.tasks:
            task.cancel()
        self.runtime.stop_all_background_commands()

    async def command(self, req: dict) -> dict:
        name = req["name"]
        args, kwargs = unpack(req["args"]), unpack(req["kwargs"])
        runtime = self.runtime
        result = None
        if name == "stop_session":
            self.stop_session()
        elif name == "side":
            key, buddy_name, question = args
            buddy = buddy_by_name(load_buddies(), buddy_name) if buddy_name else None
            if buddy_name and buddy is None:
                raise SnowError("buddy_not_found", "Buddy is no longer configured.")
            self.start_side(key, buddy, question)
        elif name == "cancel_side":
            if task := self.sides.get(args[0]):
                task.cancel()
        elif name == "close_buddy":
            await runtime.close_buddy(*args)
        elif name == "transcript":
            runtime.save_turn_transcript(runtime.session_id, *args)
        elif name == "update_entries":
            runtime.update_entries(load_models_config(runtime.config_path).entries)
        elif name == "switch_model":
            config = load_models_config(runtime.config_path)
            result = runtime.switch_model(
                select_model(config, args[0].id), args[1], entries=config.entries, **kwargs
            )
        elif name in COMMANDS:
            result = getattr(runtime, name)(*args, **kwargs)
        else:
            raise SnowError("ipc_request_invalid", "Unknown chat command.")
        return {"result": pack(result), "snapshot": pack(runtime.snapshot()), "through": self.seq}
