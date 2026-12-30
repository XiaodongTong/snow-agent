"""Headless owner of one built-in chat. Its last client may leave mid-turn."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
from collections import deque
from dataclasses import asdict
from typing import Any

from ..core import agent_events as events
from ..core import agent_live as live
from ..core import platform_ipc as ipc
from ..core import platform_proc as pp
from ..core.agent_models import read_api_key
from ..core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    AgentRuntime,
    RuntimeNote,
    RuntimeSpec,
    StateChanged,
    TurnCommitted,
    TurnEnded,
    TurnEventObserved,
    TurnPersistenceFailed,
    TurnStarted,
)
from ..core.agent_session_codec import (
    derive_session_title,
    derive_turn_preview,
    thinking_to_public_dict,
)
from ..core.agent_session_store import now_iso
from ..core.chat_wire import unpack
from ..core.errors import SnowError
from .chat_clients import ChatClients

_REPLAY_BYTES = 8 * 1024 * 1024


def _display(event: Any) -> dict | None:
    """Project display data only. Runtime objects can contain keys and callbacks."""
    if isinstance(
        event,
        (
            events.TextDelta,
            events.ThinkingDelta,
            events.ThinkingEnded,
            events.ToolCallStarted,
            events.ToolCallFinished,
            events.CompactionProgress,
            events.TransportRetry,
        ),
    ):
        return {"type": type(event).__name__, **asdict(event)}
    if isinstance(event, events.SteerInjected):
        return {"type": "steer", "texts": event.texts}
    if isinstance(event, events.TurnFinished):
        return {"type": "finished", "reply": event.reply, "files": [asdict(f) for f in event.files]}
    if isinstance(event, events.TurnFailed):
        return {"type": "failed", "code": event.code, "message": event.message}
    if isinstance(event, events.TurnCancelled):
        return {"type": "cancelled"}
    if isinstance(event, events.ModelRecoveryWait) and event.recovery:
        recovery = event.recovery
        deadline = f" · retry at {recovery.deadline}" if recovery.deadline else ""
        return {"type": "note", "message": recovery.reason + deadline}
    return None


class SessionHost:
    def __init__(self, runtime: AgentRuntime, prompt: str):
        self.runtime = runtime
        self.title = runtime.info.title or derive_session_title(prompt)
        self.created = now_iso()
        self.clients: set[asyncio.StreamWriter] = set()
        self.replay: deque[bytes] = deque()
        self.size = self.seq = 0
        self.truncated = False
        self.changed = asyncio.Event()
        self.stopping = False
        self.last_state: dict = {}
        self.outcome = ""
        saved = runtime.info.unfinished
        self.preview = saved.request.latest_reply()[-4096:] if saved else ""
        runtime.subscribe(self.observe)
        self.chat = ChatClients(runtime, self.changed)

    def status(self) -> dict:
        snap = self.runtime.snapshot()
        state = self.outcome or "idle"
        if snap.turn_running or snap.goal_running:
            state = "waiting" if snap.model_wait else "running"
        elif snap.background_running_count or snap.has_running_subagents or self.chat.tasks:
            state = "background"
        elif snap.request_paused and (snap.pending_request.recovery or not self.outcome):
            state = "paused"
        return {
            "session_id": snap.session_id,
            "cwd": str(snap.cwd),
            "model_id": snap.entry.id,
            "thinking": thinking_to_public_dict(snap.thinking),
            "created_at": self.created,
            "turn_count": snap.turn_count,
            "title": self.runtime.info.title or self.title,
            "live": state,
            "tool": snap.current_tool,
            "queued": len(snap.pending_items),
        }

    def publish(self, data: dict, *, remember: bool = True) -> None:
        self.seq += 1
        line = live.encode(dict(data, seq=self.seq))
        if len(line) >= live.MAX_LINE:
            line = live.encode(
                {"type": "note", "message": "Oversize event omitted.", "seq": self.seq}
            )
        if remember:
            self.replay.append(line)
            self.size += len(line)
            while self.size > _REPLAY_BYTES:
                self.size -= len(self.replay.popleft())
                self.truncated = True
        for writer in tuple(self.clients):
            # Slow or dead terminals must never block the agent loop.
            if writer.is_closing() or writer.transport.get_write_buffer_size() > live.MAX_LINE:
                writer.transport.abort()
                self.clients.discard(writer)
                self.changed.set()
            else:
                writer.write(line)

    def clear_replay(self) -> None:
        self.replay.clear()
        self.size = 0
        self.truncated = False
        self.preview = ""

    def observe(self, event: Any) -> None:
        if isinstance(event, TurnStarted):
            if not self.title:
                self.title = derive_session_title(event.user_text)
            self.clear_replay()
            self.outcome = ""
            self.publish({"type": "start", "text": event.user_text, "source": event.source})
        elif isinstance(event, TurnEventObserved):
            if isinstance(event.event, events.TextDelta):
                self.preview = (self.preview + event.event.text)[-4096:]
            if data := _display(event.event):
                self.publish(data)
        elif isinstance(event, TurnCommitted):
            self.clear_replay()
        elif isinstance(event, TurnEnded):
            self.outcome = (
                "failed" if event.error and event.outcome == "finished" else event.outcome
            )
            self.publish({"type": "end", "outcome": self.outcome}, remember=False)
        elif isinstance(event, (RuntimeNote, TurnPersistenceFailed)):
            self.publish({"type": "note", "message": event.message})
        elif isinstance(event, StateChanged):
            snap = event.snapshot
            if snap.last_outcome == "cancelled" and not snap.turn_running:
                if snap.pending_request is None:
                    # An explicit discard must not leave a stale live row or preview.
                    self.title = self.runtime.info.title
                    self.outcome = ""
                    self.clear_replay()
                else:
                    self.outcome = "cancelled"
            state = self.status()
            if state != self.last_state:
                self.last_state = state
                self.publish(dict(type="state", **state), remember=False)
            self.changed.set()

    def control(self, req: dict) -> dict:
        op = req.get("op")
        if op in ("status", "show"):
            status = self.status()
            if op == "show":
                status["preview"] = self.preview
            if self.title and not self.runtime.snapshot().persisted:
                status["unfinished"] = {
                    "state": "running", "user_preview": self.title,
                    "reply_preview": derive_turn_preview(self.preview),
                    "tool_call_count": 0, "files": [],
                    "created_at": self.created, "updated_at": self.created,
                }
            return status
        if op == "send":
            delivery = "steer" if req.get("steer") else "queue"
            result = self.runtime.submit(req.get("text"), delivery=delivery)
            if not result.accepted:
                raise SnowError("session_unavailable", "The host is closing.")
        elif op == "stop":
            if self.runtime.request_paused and self.runtime.pending_request.recovery:
                self.runtime.cancel_request()
            else:
                self.chat.stop_session()
        elif op == "retry":
            if req.get("cancel"):
                self.runtime.cancel_request()
            else:
                self.runtime.retry_request()
        elif op == "promote":
            if self.runtime.turn_running:
                self.runtime.promote(latest=True)
            else:
                self.runtime.resume_inbox()
        else:
            raise SnowError("ipc_request_invalid", "Unknown chat request.")
        return {"session_id": self.runtime.session_id, "accepted": True}

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if not isinstance(req, dict) or self.stopping:
                return
            if req.get("op") == "chat":
                self.chat.attach(writer, notify=req.get("notify") is True)
                await writer.drain()
                await reader.read(1)
            elif req.get("op") == "attach":
                # No await between snapshot and registration: every concurrent
                # commit is either in that history prefix or in this stream.
                writer.write(
                    live.encode(
                        dict(
                            type="snapshot",
                            **self.status(),
                            config=str(self.runtime.config_path.absolute()),
                            truncated=self.truncated,
                            through=self.seq,
                        )
                    )
                )
                writer.writelines(self.replay)
                self.clients.add(writer)
                self.changed.set()
                await writer.drain()
                await reader.read(1)
            else:
                try:
                    response = (
                        await self.chat.command(req)
                        if req.get("op") == "command"
                        else self.control(req)
                    )
                except SnowError as exc:
                    response = {"error": exc.to_dict()}
                except (KeyError, ValueError, TypeError, IndexError):
                    response = {
                        "error": {"code": "ipc_request_invalid", "message": "Invalid chat command."}
                    }
                writer.write(live.encode(response))
                await writer.drain()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            self.clients.discard(writer)
            self.chat.remove(writer)
            writer.close()

    async def run(self, prompt: str) -> None:
        path = live.directory(create=True) / self.runtime.session_id
        loop = asyncio.get_running_loop()
        if ipc.endpoint_exists(path) and live.status(self.runtime.session_id) is None:
            ipc.cleanup(path)
        server = await ipc.start_local_async_server(path, self.handle, limit=live.MAX_COMMAND)
        restore = pp.install_async_interrupt(loop, self.terminate, signal.SIGTERM)
        try:
            async with server:
                if prompt:
                    self.runtime.submit(prompt)
                else:
                    # Keep an empty host alive until the creator attaches or dies.
                    startup = os.dup(0)
                _respond(
                    {
                        "session_id": self.runtime.session_id,
                        "cwd": str(self.runtime.cwd),
                        "model_id": self.runtime.entry.id,
                    }
                )
                if not prompt:
                    await _wait_creator(startup)
                while not self.stopping:
                    self.changed.clear()
                    snap = self.runtime.snapshot()
                    if not (
                        self.clients
                        or self.chat.writers
                        or self.chat.tasks
                        or snap.goal_running
                        or snap.interaction
                        or snap.turn_running
                        or snap.background_running_count
                        or snap.has_running_subagents
                        or (
                            snap.pending_items
                            and not snap.inbox_paused
                            and not snap.request_paused
                        )
                        or (
                            self.runtime.has_background_work
                            and not snap.notifications_paused
                            and not snap.request_paused
                        )
                    ):
                        break
                    await self.changed.wait()
                self.stopping = True
        finally:
            restore()
            ipc.cleanup(path)
            for writer in self.clients | self.chat.writers.keys():
                writer.close()

    def terminate(self) -> None:
        self.stopping = True
        self.changed.set()


async def _wait_creator(fd: int) -> None:
    try:
        if pp.WINDOWS:
            # EOF on a closed pipe surfaces as ERROR_BROKEN_PIPE. Polling keeps
            # shutdown bounded even if the client never closes its end.
            with os.fdopen(fd, "rb") as stream:
                for _ in range(300):
                    if pp.pipe_available(stream.fileno()):
                        break
                    await asyncio.sleep(0.05)
        else:
            with socket.socket(fileno=fd) as startup:
                startup.setblocking(False)
                loop = asyncio.get_running_loop()
                await asyncio.wait_for(loop.sock_recv(startup, 1), 15)
    except (OSError, asyncio.TimeoutError):
        pass


def _respond(data: dict) -> None:
    sys.stdout.buffer.write(live.encode(data))
    sys.stdout.buffer.flush()
    # Release the creator's pipes before any tools are spawned.
    with open(os.devnull, "r+b") as null:
        os.dup2(null.fileno(), 0)
        os.dup2(null.fileno(), 1)


async def _serve(spec: dict) -> None:
    runtime = AgentRuntime.open(
        RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES,
            session_id=spec.get("session_id"),
            continue_latest=spec.get("continue_latest", False),
            worktree=unpack(spec.get("worktree")),
            cwd=spec["cwd"],
            config_path=spec["config"],
            model_id=spec["model"],
        )
    )
    try:
        if spec["prompt"]:
            read_api_key(runtime.entry)
        if thinking := unpack(spec.get("thinking")):
            runtime.switch_model(runtime.entry, thinking, remember_default=False)
        runtime.attach_loop()
        await SessionHost(runtime, spec["prompt"]).run(spec["prompt"])
    finally:
        await runtime.close()


def main() -> int:
    try:
        asyncio.run(_serve(json.loads(sys.stdin.buffer.readline(live.MAX_LINE))))
    except SnowError as exc:
        _respond({"error": exc.to_dict()})
        return 1
    except (OSError, ValueError):
        _respond(
            {
                "error": {
                    "code": "session_start_failed",
                    "message": "Could not open the local chat host.",
                }
            }
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
