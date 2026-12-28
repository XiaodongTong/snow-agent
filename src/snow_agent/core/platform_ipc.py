"""Local JSON-line transport. Authenticate loopback clients before dispatch."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import socket
import tempfile
from contextlib import suppress
from pathlib import Path

from . import platform_fs as fs
from .util import process_alive, process_start_time

WINDOWS = os.name == "nt"
_HOST = "127.0.0.1"


def run_root() -> Path:
    return Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local") / "snow-agent/run"


def _descriptor(path: Path) -> dict:
    if (
        fs.is_symlink_or_junction(path.parent)
        or fs.is_symlink_or_junction(path)
        or not path.is_file()
        or path.stat().st_size > 1024
    ):
        raise FileNotFoundError(path)
    try:
        data = json.loads(path.read_bytes())
        if (
            isinstance(data, dict)
            and data.get("v") == 1
            and data.get("host") == _HOST
            and type(data.get("port")) is int
            and 0 < data["port"] < 65536
            and type(data.get("pid")) is int
            and 0 < data["pid"] <= 0xFFFFFFFF
            and re.fullmatch("[0-9a-f]{64}", data.get("token", ""))
            and isinstance(data.get("started_at"), str)
            and data["started_at"]
            and (os.name != "nt" or re.fullmatch(r"win:[0-9]+", data["started_at"]))
        ):
            return data
    except (ValueError, TypeError, RecursionError):
        pass
    raise FileNotFoundError(path)


def _expire(path: Path, data: dict) -> None:
    with suppress(OSError):
        if _descriptor(path) == data:
            path.unlink()


def endpoint_exists(path: Path) -> bool:
    if not WINDOWS:
        return path.is_socket()
    try:
        data = _descriptor(path)
        if process_alive(data["pid"], data["started_at"]):
            return True
        _expire(path, data)
    except OSError:
        pass
    return False


def cleanup(path: Path) -> None:
    with suppress(OSError):
        if WINDOWS:
            _descriptor(path)
        elif not path.is_socket():
            return
        path.unlink()


def _publish(path: Path, port: int, token: str) -> None:
    if fs.is_symlink_or_junction(path.parent):
        raise PermissionError("Unsafe IPC directory")
    pid = os.getpid()
    started = process_start_time(pid)
    if not started:
        raise OSError("Cannot establish endpoint ownership")
    data = {"v": 1, "host": _HOST, "port": port, "token": token, "pid": pid, "started_at": started}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
    try:
        name.write_bytes(json.dumps(data).encode())
        fs.atomic_link_or_replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def _authenticated(line: bytes, token: str) -> bool:
    try:
        data = json.loads(line)
        supplied = data.get("auth") if isinstance(data, dict) else None
        return isinstance(supplied, str) and hmac.compare_digest(supplied, token)
    except (ValueError, TypeError, RecursionError):
        return False


def listen_sync(path: Path) -> tuple[socket.socket, str | None]:
    sock = socket.socket(socket.AF_INET if WINDOWS else socket.AF_UNIX)
    try:
        sock.bind((_HOST, 0) if WINDOWS else str(path))
        sock.listen(4)
        token = secrets.token_hex(32) if WINDOWS else None
        if token:
            _publish(path, sock.getsockname()[1], token)
        return sock, token
    except BaseException:
        sock.close()
        raise


def authenticate_sync(conn: socket.socket, token: str | None) -> bool:
    if not token:
        return True
    previous = conn.gettimeout()
    try:
        conn.settimeout(3)
        with conn.makefile("rb", buffering=0) as reader:
            line = reader.readline(256)
            return line.endswith(b"\n") and _authenticated(line, token)
    except OSError:
        return False
    finally:
        conn.settimeout(previous)


async def _authenticate(reader, token: str) -> bool:
    line = bytearray()
    for _ in range(256):
        byte = await reader.read(1)
        if not byte:
            return False
        if byte == b"\n":
            return _authenticated(bytes(line), token)
        line.extend(byte)
    return False


async def start_local_async_server(path: Path, handler, *, limit: int):
    if not WINDOWS:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(path))
            fs.chmod_private(path, 0o600)
            return await asyncio.start_unix_server(handler, sock=sock, limit=limit)
        except BaseException:
            sock.close()
            raise

    token = secrets.token_hex(32)

    async def dispatch(reader, writer):
        try:
            if await asyncio.wait_for(_authenticate(reader, token), 3):
                await handler(reader, writer)
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(dispatch, _HOST, 0, limit=limit)
    try:
        _publish(path, server.sockets[0].getsockname()[1], token)
        return server
    except BaseException:
        server.close()
        await server.wait_closed()
        raise


def connect_local_sync(path: Path, *, timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_INET if WINDOWS else socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        if WINDOWS:
            data = _descriptor(path)
            if not process_alive(data["pid"], data["started_at"]):
                _expire(path, data)
                raise FileNotFoundError(path)
            try:
                sock.connect((_HOST, data["port"]))
            except ConnectionRefusedError:
                _expire(path, data)
                raise
            sock.sendall(json.dumps({"auth": data["token"]}).encode() + b"\n")
        else:
            sock.connect(str(path))
        return sock
    except BaseException:
        sock.close()
        raise
