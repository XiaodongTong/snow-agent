"""Terminal-side session binding. Switching replaces a subscription, never the owner."""

from __future__ import annotations

import asyncio
import inspect
import socket
import time
import uuid
from dataclasses import replace
from functools import partial
from pathlib import Path

from . import agent_buddy_store as buddies
from . import agent_goal as goal
from . import agent_live as live
from . import agent_runtime as rt
from . import platform_ipc as ipc
from .agent_models import load_models_config
from .agent_notify import can_notify
from .agent_session_store import SessionStore
from .chat_wire import COMMANDS, pack, unpack
from .errors import SnowError


def _greeting(sock: socket.socket) -> dict:
    """Consume exactly one greeting; an event may already follow in the same read."""
    line = bytearray()
    while len(line) < live.MAX_LINE:
        data = sock.recv(65536, socket.MSG_PEEK)
        if not data:
            break
        end = data.find(b"\n")
        line.extend(sock.recv(len(data) if end < 0 else end + 1))
        if line.endswith(b"\n"):
            return live.decode(bytes(line))
    raise SnowError("session_disconnected", "No complete chat greeting.")


class Binding:
    """A reserved stream and its corresponding committed history prefix."""

    def __init__(self, sid: str):
        self.sock = ipc.connect_local_sync(live.endpoint(sid), timeout=5)
        try:
            self.sock.sendall(live.encode({"op": "chat", "notify": can_notify()}))
            hello = _greeting(self.sock)
            self.sock.setblocking(False)
            self.snapshot = unpack(hello["snapshot"])
            self.config = load_models_config(hello["config"])
            self.through = hello["through"]
            self.truncated = hello["truncated"]
            self.background = hello["background"]
            elapsed = hello.get("turn_elapsed")
            self.turn_started_at: float | None = (
                time.monotonic() - float(elapsed)
                if isinstance(elapsed, (int, float))
                and not isinstance(elapsed, bool)
                and elapsed >= 0
                else None
            )
            self.replaying = True
            snap = self.snapshot
            turns = []
            unfinished = None
            if snap.persisted:
                # A turn committed after the greeting is delivered by the stream.
                history = SessionStore().load_session(sid, include_turns=True)
                # Running turns already arrive on the live stream. Only replay a
                # stopped turn from storage, including an abandoned running row.
                if snap.request_paused and snap.pending_request.recovery is None:
                    unfinished = history.unfinished
                    if unfinished and unfinished.state == "running":
                        unfinished = replace(unfinished, state="interrupted")
                count = 0
                for turn in history.turns:
                    if not turn.buddy or turn.messages:
                        count += 1
                    if count > snap.turn_count:
                        break
                    turns.append(turn)
            self.info = replace(
                unpack(hello["info"]),
                turns=tuple(turns),
                unfinished=unfinished,
                total_turns=snap.turn_count,
                entry=snap.entry,
                thinking=snap.thinking,
                cwd=snap.cwd,
                worktree=snap.worktree,
            )
        except BaseException:
            self.sock.close()
            raise

    async def events(self):
        reader, writer = await asyncio.open_connection(sock=self.sock.dup(), limit=live.MAX_LINE)
        try:
            while True:
                yield live.decode(await reader.readline())
        finally:
            writer.close()


def _connect(spec: rt.RuntimeSpec) -> Binding:
    sid = spec.session_id
    if sid and spec.continue_latest:
        raise SnowError("invalid_arguments", "Specify at most one of --continue or --session.")
    if spec.continue_latest and not sid:
        directory = str(Path(spec.cwd or ".").resolve())
        meta = SessionStore().latest_session_for_cwd(directory)
        sid = meta.session_id if meta else None
    try:
        if sid and ipc.endpoint_exists(live.endpoint(sid)):
            try:
                target = Binding(sid)
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            else:
                if spec.cwd is not None and Path(spec.cwd).resolve() != target.snapshot.cwd:
                    target.sock.close()
                    raise SnowError(
                        "session_cwd_mismatch", "The live chat belongs to another workspace."
                    )
                if spec.model_id and spec.model_id != target.snapshot.entry.id:
                    target.sock.close()
                    raise SnowError(
                        "invalid_arguments", "A live chat already has a selected model."
                    )
                return target
        config = spec.config.config_path if spec.config else spec.config_path
        with live.start_host(
            prompt="",
            cwd=str(spec.cwd) if spec.cwd else None,
            config=str(config) if config else None,
            model=spec.model_id,
            session_id=sid,
            continue_latest=spec.continue_latest and not sid,
            worktree=pack(spec.worktree),
            thinking=pack(spec.thinking),
        ) as host:
            return Binding(host["session_id"])
    except (ValueError, OSError, KeyError) as exc:
        raise SnowError("session_start_failed", "Could not connect to the chat host.") from exc


class ChatConnection:
    """Present the runtime command and observer interface to the interactive UI.

    Commands return a snapshot immediately. The sequence watermark prevents
    older notifications queued on the event stream from reverting that state.
    """

    persistent = True
    hosted = True
    on_side = None
    on_notify = None

    def __init__(self, spec: rt.RuntimeSpec):
        self.binding = _connect(spec)
        self.observers = []
        self.reader = None
        self.sides = {}

    def __getattr__(self, name):
        if name in COMMANDS:
            return partial(self.command, name)
        if name in {
            "cwd",
            "worktree",
            "mode",
            "entry",
            "thinking",
            "session_id",
            "turn_running",
            "has_running_subagents",
            "running_subagents",
            "waiting_for_subagents",
            "goal_running",
            "pending_request",
            "request_paused",
        }:
            return getattr(self.snapshot(), name)
        raise AttributeError(name)

    @property
    def entries(self):
        return self.binding.config.entries

    @property
    def default_model_id(self):
        return self.binding.config.default_id

    @property
    def config_path(self):
        return self.binding.config.config_path

    @property
    def info(self):
        return self.binding.info

    @property
    def has_background_support(self):
        return self.binding.background

    @property
    def replaying(self) -> bool:
        return self.binding.replaying

    @property
    def turn_elapsed(self) -> float | None:
        started = self.binding.turn_started_at
        if started is None or not (self.turn_running or self.waiting_for_subagents):
            return None
        return max(0.0, time.monotonic() - started)

    def snapshot(self) -> rt.RuntimeSnapshot:
        return self.binding.snapshot

    def subscribe(self, observer):
        self.observers.append(observer)
        return lambda: self.observers.remove(observer)

    def command(self, name, *args, **kwargs):
        result = live.request(
            self.session_id, "command", name=name, args=pack(args), kwargs=pack(kwargs)
        )
        self.binding.snapshot = unpack(result["snapshot"])
        self.binding.through = result["through"]
        return unpack(result["result"])

    def running_background_commands(self, *, include_output=False):
        if not include_output:
            return self.snapshot().background_commands
        return self.command("running_background_commands", include_output=True)

    def clear_outcome(self):
        if self.snapshot().last_outcome:
            self.command("clear_outcome")

    def retry_request(self, *, automatic=False):
        if not automatic or (self.request_paused and self.pending_request.recovery is not None):
            self.command("retry_request", automatic=automatic)

    def attach_loop(self):
        if self.reader is None:
            self.reader = asyncio.create_task(self.follow(self.binding))

    async def emit(self, event):
        for observer in tuple(self.observers):
            work = observer(event)
            if inspect.isawaitable(work):
                await work

    async def follow(self, binding: Binding) -> None:
        try:
            if binding.truncated:
                await self.emit(rt.RuntimeNote(self.session_id, "Earlier live output omitted."))
            async for data in binding.events():
                if self.binding is not binding:
                    return
                if data.get("ready"):
                    binding.replaying = False
                    await self.emit(rt.StateChanged(self.snapshot()))
                    if request := self.snapshot().interaction:
                        await self.emit(rt.InteractionRequested(self.session_id, request))
                    continue
                if "started" in data:
                    key = data["started"]
                    if self.on_side and key not in self.sides:
                        self.on_side(
                            key, unpack(data["buddy"]), data["question"], data["automatic"]
                        )
                    continue
                if "side" in data:
                    await self.side_event(data)
                    continue
                event = unpack(data["event"])
                if isinstance(event, rt.StateChanged):
                    if data["seq"] > binding.through:
                        binding.snapshot = event.snapshot
                    else:
                        event = rt.StateChanged(self.snapshot())
                elif isinstance(event, rt.InteractionRequested):
                    if (
                        data["seq"] <= binding.through
                        and event.request != self.snapshot().interaction
                    ):
                        continue
                    binding.snapshot = replace(self.snapshot(), interaction=event.request)
                elif isinstance(event, rt.TurnStarted) and data["seq"] > binding.through:
                    binding.truncated = False
                    if binding.turn_started_at is None:
                        binding.turn_started_at = time.monotonic()
                elif (
                    isinstance(event, rt.GoalEventObserved)
                    and isinstance(event.event, goal.GoalRoundStarted)
                    and data["seq"] > binding.through
                ):
                    binding.turn_started_at = time.monotonic()
                elif isinstance(event, rt.TurnEnded) and data["seq"] > binding.through:
                    if event.task_settled:
                        binding.turn_started_at = None
                elif isinstance(event, rt.TurnCommitted) and event.turn_no:

                    def save(text, number=event.turn_no):
                        if self.binding is binding:
                            self.command("transcript", number, text)

                    if not binding.truncated:
                        event = replace(event, save_transcript=save)
                await self.emit(event)
                if (
                    data.get("notify")
                    and not binding.replaying
                    and self.binding is binding
                    and self.on_notify
                ):
                    self.on_notify(event)
        except (OSError, ValueError, SnowError):
            if self.binding is binding:
                await self.emit(rt.RuntimeNote(self.session_id, "Chat host disconnected.", "error"))

    def stop_session(self):
        self.command("stop_session")

    def switch(self, spec, kind, on_done):
        destination = _connect(spec)
        previous = self.snapshot()
        self.close_sync()
        self.binding = destination
        event = rt.SessionSwitched(
            self.session_id, self.info, previous.session_id, previous.persisted, kind
        )
        for observer in tuple(self.observers):
            observer(event)
        if on_done:
            on_done(self.info)
        # Resumed streams are started after the history viewport has been reset.
        if kind != "resume" or not on_done:
            self.attach_loop()
        return self.info

    def request_switch_to_new(self, *, workspace=None, kind=None, on_done=None):
        return self.switch(
            rt.RuntimeSpec(
                cwd=workspace or self.cwd,
                config_path=self.config_path,
                model_id=self.entry.id,
                thinking=self.thinking,
                worktree=self.worktree if workspace is None else None,
            ),
            kind or "new",
            on_done,
        )

    def request_switch_to_resumed(self, sid, *, config=None, on_done=None):
        if sid == self.session_id and self.reader and not self.reader.done():
            return self.info
        return self.switch(
            rt.RuntimeSpec(session_id=sid, config_path=self.config_path), "resume", on_done
        )

    def list_buddy_sessions(self):
        return buddies.list_buddy_sessions(SessionStore(), self.cwd)

    def preview_buddy(self, sid):
        return buddies.preview_buddy(SessionStore(), self.cwd, sid)

    def fork_buddy(self, preview):
        return buddies.fork_buddy(SessionStore(), self.cwd, preview)

    def ask_side(self, question, observer):
        return self.ask_buddy(None, question, observer)

    def ask_buddy(self, buddy, question, observer, *, automatic=False):
        key = uuid.uuid4().hex
        self.command("side", key, buddy.name if buddy else None, question)
        return self.join_side(key, observer)

    def join_side(self, key, observer):
        binding = self.binding
        future = asyncio.get_running_loop().create_future()
        completed = None

        def observe(event):
            # Deliver the final answer on the side task. The shared reader
            # must keep draining main turns even if presentation stalls or fails.
            nonlocal completed
            if isinstance(event, rt.TaskCompleted):
                completed = event
                return None
            return observer(event)

        async def wait():
            try:
                await future
                if completed is not None:
                    work = observer(completed)
                    if inspect.isawaitable(work):
                        await work
                    return completed.outcome
            except asyncio.CancelledError:
                if self.binding is binding and key in self.sides:
                    self.command("cancel_side", key)
                raise
            finally:
                self.sides.pop(key, None)

        self.sides[key] = observe, future
        return asyncio.create_task(wait())

    async def side_event(self, data):
        pair = self.sides.get(data["side"])
        if pair is None:
            return
        observer, future = pair
        if future.done():
            return
        if data.get("done"):
            if data["cancelled"]:
                future.cancel()
            elif data["failed"]:
                future.set_exception(SnowError("side_failed", "Side question failed."))
            else:
                future.set_result(None)
        else:
            work = observer(unpack(data["event"]))
            if inspect.isawaitable(work):
                await work

    async def close_buddy(self, name):
        self.command("close_buddy", name)

    def close_sync(self):
        for _, future in self.sides.values():
            future.cancel()
        self.sides.clear()
        if self.reader:
            self.reader.cancel()
            self.reader = None
        self.binding.sock.close()

    async def close(self):
        self.close_sync()
