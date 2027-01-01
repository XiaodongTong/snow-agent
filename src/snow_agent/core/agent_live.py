"""Local, per-session endpoints. Private startup and attachment channels."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import stat
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from . import platform_ipc as ipc
from . import platform_proc as pp
from .agent_session_codec import validate_session_id
from .config import resolve_config_dir
from .errors import SnowError
from .runtime_exec import module_command

MAX_LINE = 16 * 1024 * 1024
# Commands may carry several individually validated Base64 image attachments.
MAX_COMMAND = 64 * 1024 * 1024


def directory(*, create: bool = False) -> Path:
    # Keep sun_path short even with a long config directory on macOS.
    key = hashlib.sha256(os.fsencode(fs.path_key(resolve_config_dir()))).hexdigest()[:24]
    if ipc.WINDOWS:
        root = ipc.run_root() / key
        if create:
            root.mkdir(parents=True, exist_ok=True)
        if fs.is_symlink_or_junction(root) or (root.exists() and not root.is_dir()):
            raise SnowError("ipc_socket_dir_unsafe", "Unsafe local chat directory.")
        return root
    root = Path(f"/tmp/snow-chat-{os.geteuid()}-{key}")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    try:
        info = root.lstat()
    except FileNotFoundError:
        if create:
            raise
        return root
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise SnowError("ipc_socket_dir_unsafe", "Unsafe local chat socket directory.")
    return root


def endpoint(sid: str) -> Path:
    validate_session_id(sid)
    return directory() / sid


def encode(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def decode(data: bytes) -> dict:
    if not data:
        raise SnowError("session_disconnected", "The session host disconnected.")
    payload = json.loads(data)
    if error := payload.get("error"):
        raise SnowError(**error)
    return payload


def create(
    prompt: str, *, cwd: str | None = None, model: str | None = None, config: str | None = None
) -> dict:
    """Wait only for startup. Use private pipes on Windows or a socketpair on POSIX."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise SnowError("invalid_task_input", "Provide a non-empty prompt.")
    with start_host(prompt=prompt, cwd=cwd, model=model, config=config) as result:
        return result


@contextmanager
def start_host(**spec: Any) -> Iterator[dict]:
    """Keep the startup channel open until the first terminal has subscribed."""
    data = encode(spec)
    if len(data) >= MAX_LINE:
        raise SnowError("invalid_task_input", "Prompt exceeds the local message limit.")
    try:
        if ipc.WINDOWS:
            with _startup_pipes(data) as result:
                yield result
            return
        with _startup_channel() as channel:
            channel.settimeout(15)
            channel.sendall(data)
            with channel.makefile("rb") as stream:
                yield decode(stream.readline(MAX_LINE))
    except (OSError, ValueError) as exc:
        raise SnowError("session_start_failed", "Could not start the session host.") from exc


@contextmanager
def _startup_pipes(data: bytes):
    process = pp.spawn_detached(
        module_command("snow_agent.runtime.session_host"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    threading.Thread(target=process.wait, daemon=True).start()
    with process.stdin as writer, process.stdout as reader:
        # Large prompts can fill the pipe before the host starts reading.
        timer = threading.Timer(15, process.kill)
        timer.start()
        try:
            writer.write(data)
            writer.flush()
            result = decode(reader.readline(MAX_LINE))
        finally:
            timer.cancel()
        yield result


def _startup_channel() -> socket.socket:
    parent, child = socket.socketpair()
    try:
        with child:
            process = pp.spawn_detached(
                module_command("snow_agent.runtime.session_host"),
                stdin=child,
                stdout=child,
                stderr=subprocess.DEVNULL,
            )
    except BaseException:
        parent.close()
        raise
    # A long-lived chat can create many sessions. Reap each without keeping
    # the creator alive or forwarding its terminal signals to the host.
    threading.Thread(target=process.wait, daemon=True).start()
    return parent


def request(sid: str, op: str, **fields: Any) -> dict:
    path = endpoint(sid)
    line = encode(dict(op=op, **fields))
    limit = MAX_COMMAND if op == "command" else MAX_LINE
    if len(line) >= limit:
        raise SnowError("invalid_task_input", "Message exceeds the local message limit.")
    try:
        with ipc.connect_local_sync(path, timeout=15 if op == "command" else 2) as sock:
            sock.sendall(line)
            with sock.makefile("rb") as stream:
                return decode(stream.readline(limit))
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise SnowError(
            "session_not_live",
            f"No live session host for {sid}.",
            next_steps=(f"snow agent chat --session {sid}",),
        ) from exc
    except (OSError, ValueError) as exc:
        raise SnowError("session_disconnected", "Cannot reach the session host.") from exc


def status(sid: str, *, preview: bool = False) -> dict | None:
    if not ipc.endpoint_exists(endpoint(sid)):
        return None
    try:
        return request(sid, "show" if preview else "status")
    except SnowError as exc:
        if exc.code != "session_not_live":
            raise
        return None


def discover(cwd: str | None = None) -> dict[str, dict]:
    target = str(Path(cwd).resolve()) if cwd else None
    sessions = {}
    for path in directory().glob("s-*"):
        try:
            item = status(path.name)
            if item and (target is None or fs.same_path(item["cwd"], target)):
                sessions[path.name] = item
        except SnowError:
            continue
    return sessions


class Attachment:
    """Reserve the host before mounting a terminal, even if the turn ends meanwhile."""

    def __init__(self, sid: str):
        self.sid = sid
        self.writer: asyncio.StreamWriter | None = None
        try:
            self.sock = ipc.connect_local_sync(endpoint(sid), timeout=3)
            self.sock.sendall(encode({"op": "attach"}))
            # Leave every byte after the greeting for the asyncio reader.
            with self.sock.makefile("rb", buffering=0) as stream:
                self.snapshot = decode(stream.readline(65536))
            self.sock.setblocking(False)
        except BaseException as exc:
            if hasattr(self, "sock"):
                self.close()
            if isinstance(exc, (OSError, ValueError)):
                raise SnowError("session_not_live", f"Cannot attach to {sid}.") from exc
            raise

    def close(self) -> None:
        if self.writer is None:
            self.sock.close()
        elif not self.writer.is_closing():
            self.writer.close()

    async def events(self):
        try:
            reader, self.writer = await asyncio.open_connection(sock=self.sock, limit=MAX_LINE)
            try:
                while True:
                    yield decode(await reader.readline())
            finally:
                self.close()
        except (OSError, ValueError) as exc:
            raise SnowError("session_disconnected", "The session host disconnected.") from exc


def attach(sid: str) -> Attachment | None:
    if not ipc.endpoint_exists(endpoint(sid)):
        return None
    try:
        return Attachment(sid)
    except SnowError as exc:
        if exc.code != "session_not_live":
            raise
        return None


async def watch(sid: str, emit: Callable[[str], None] | None = None) -> dict:
    """Read-only observation through the end of the current turn."""
    connection = Attachment(sid)
    try:
        snap = connection.snapshot
        if snap["live"] not in ("running", "waiting", "background"):
            return {"session_id": sid, "outcome": snap["live"]}
        reply = ""
        async for event in connection.events():
            kind = event["type"]
            if kind == "TextDelta" and emit:
                emit(event["text"])
            elif kind == "ToolCallStarted" and emit:
                emit(f"\n[{event['name']}]\n")
            elif kind == "note" and emit:
                emit(f"\n{event['message']}\n")
            elif kind == "failed":
                reply = event["message"]
                if emit:
                    emit(reply)
            elif kind == "finished":
                reply = event["reply"]
            elif kind == "end":
                return {"session_id": sid, "outcome": event["outcome"], "reply": reply}
    finally:
        connection.close()
