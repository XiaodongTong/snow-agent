"""Local one-line Steer protocol for a foreground agent run."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from . import task_socket
from .agent_runtime import AgentRuntime
from .errors import SnowError


def send(path: Path, text: str) -> bool:
    """An absent or closing runtime leaves delivery to the next worker poll."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(path))
            client.sendall(json.dumps({"type": "steer", "text": text}).encode() + b"\n")
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(4096))
                return isinstance(reply, dict) and reply.get("ok") is True
    except (OSError, ValueError):
        return False


def _submit(runtime: AgentRuntime, request: Any, running_at_connect: bool) -> None:
    if not isinstance(request, dict) or request.get("type") != "steer":
        raise SnowError("ipc_request_invalid", "Expected a steer request.")
    text = request.get("text")
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        raise SnowError("invalid_task_input", "Provide non-empty instruction text without NUL.")
    text.encode("utf-8")
    if running_at_connect and runtime.turn_running:
        if runtime.submit(text, delivery="steer", resolve_skill=False).accepted:
            return
    raise SnowError("steer_not_running", "No active turn can accept this instruction.")


@asynccontextmanager
async def listen(runtime: AgentRuntime, address: str | None) -> AsyncIterator[None]:
    if address is None:
        yield
        return
    path = Path(address)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        running = runtime.turn_running
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 5)
                _submit(runtime, json.loads(line), running)
                reply = {"ok": True}
            except SnowError as err:
                reply = {"ok": False, "error": err.to_dict()}
            except (ValueError, TimeoutError, RecursionError):
                reply = {"ok": False, "error": {"code": "ipc_request_invalid",
                                                "message": "Expected one JSON line."}}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    # Bind explicitly so asyncio cannot unlink someone else's listening socket.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            task_socket.prepare(path, None, replace=False)
            sock.bind(str(path))
        except OSError as err:
            raise SnowError("ipc_socket_unavailable", "Cannot bind the Steer socket.",
                            next_steps=("Use a free path in a writable directory.",)) from err
        try:
            os.chmod(path, 0o600)
            server = await asyncio.start_unix_server(handle, sock=sock, limit=128 * 1024)
            async with server:
                yield
        finally:
            task_socket.cleanup(path)
