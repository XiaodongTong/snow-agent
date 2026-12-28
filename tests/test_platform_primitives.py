"""The same process, storage and IPC contracts apply to both families of OS."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from snow_agent.core import platform_fs as fs
from snow_agent.core import platform_ipc as ipc
from snow_agent.core import platform_locks as locks
from snow_agent.core import platform_proc as pp
from snow_agent.core.config_yaml import atomic_write_yaml
from snow_agent.core.task_locks import probe_holder
from snow_agent.core.util import process_alive, process_start_time


def test_lock_contended_but_holder_readable_across_processes(tmp_path):
    path = tmp_path / "锁"
    code = """
import sys
from snow_agent.core.platform_locks import open_lock, lock_fd, write_locked_payload
fd = open_lock(sys.argv[1])
assert lock_fd(fd)
write_locked_payload(fd, b'{"pid": 7}')
print("ok", flush=True)
sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as owner:
        try:
            assert owner.stdout.readline().strip() == b"ok"
            assert probe_holder(path) == {"pid": 7}
            assert path.read_bytes() == b'{"pid": 7}'
        finally:
            owner.kill()
    fd = locks.open_lock(path)
    try:
        assert locks.lock_fd(fd, blocking=False)
        locks.write_locked_payload(fd, b"{}\n")
        assert path.read_bytes() == b"{}\n"
        locks.unlock_fd(fd)
    finally:
        os.close(fd)


def test_atomic_parallel_writes_and_paths(tmp_path):
    path = tmp_path / "Config"
    values = [str(i) * 65536 + "\n" for i in range(20)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda value: atomic_write_yaml(path, value), values))
    assert path.read_bytes().decode() in values
    assert fs.same_path(path, path.parent / "." / path.name)
    if os.name == "nt":
        assert fs.same_path(path, str(path).swapcase())
        assert not fs.same_path(r"C:\project", r"D:\project")


def test_process_identity_and_group_cleanup(tmp_path):
    child = tmp_path / "pid"
    code = """
import sys, subprocess, time, pathlib
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
pathlib.Path(sys.argv[1]).write_text(str(p.pid))
time.sleep(30)
"""
    proc = pp.spawn_managed([sys.executable, "-c", code, str(child)])
    try:
        deadline = time.monotonic() + 5
        while not (child.exists() and child.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int(child.read_text())
        started = process_start_time(pid)
        assert started and process_alive(pid, started)
        assert not process_alive(pid, "win:0")
    finally:
        pp.signal_group(proc, pp.STOP_KILL)
        proc.wait(timeout=5)
    deadline = time.monotonic() + 5
    while process_alive(pid, started) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not process_alive(pid, started)


def test_loopback_auth_and_stale_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, "WINDOWS", True)
    path = tmp_path / "local.sock"
    received = []

    async def handler(reader, writer):
        received.append(await reader.readline())
        writer.write(b"ok\n")
        await writer.drain()

    def clients():
        data = json.loads(path.read_bytes())
        assert data["host"] == "127.0.0.1" and len(data["token"]) == 64
        assert ipc.endpoint_exists(path)
        with socket.create_connection((data["host"], data["port"]), timeout=3) as sock:
            sock.sendall(b'{"auth":"bad"}\nprivate\n')
            assert sock.recv(16) == b""
        with ipc.connect_local_sync(path, timeout=3) as sock:
            sock.sendall(b"request\n")
            assert sock.recv(16) == b"ok\n"

    async def run():
        async with await ipc.start_local_async_server(path, handler, limit=4096):
            await asyncio.to_thread(clients)

    asyncio.run(run())
    assert received == [b"request\n"]
    with pytest.raises(ConnectionRefusedError):
        ipc.connect_local_sync(path, timeout=3)
    assert not path.exists()


def test_windows_shell_and_exit_hint(monkeypatch):
    from snow_agent.core import exit_cwd

    monkeypatch.setattr(pp, "powershell", lambda: "pwsh")
    args = pp.powershell_argv("Write-Output 雪")
    assert args[0] == "pwsh" and "UTF8Encoding" in args[-1]
    assert "$LASTEXITCODE" in args[-1]
    monkeypatch.setattr(sys, "platform", "win32")
    assert (
        exit_cwd.exit_cwd_command(r"C:\it's here") == "Set-Location -LiteralPath 'C:\\it''s here'\n"
    )


def test_windows_pathext_under_working_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "WINDOWS", True)
    monkeypatch.setenv("PATHEXT", ".exe;.cmd;.bat")
    folder = tmp_path / "程序 files"
    folder.mkdir()
    path = folder / "test.cmd"
    path.touch()
    assert pp.resolve_program("程序 files/test", tmp_path) == str(path)
    assert pp.resolve_program(str(path)) == str(path)
    assert pp.resolve_program("程序 files/other", tmp_path) is None


def test_loopback_sync_rejects_bad_auth_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, "WINDOWS", True)
    path = tmp_path / "task.sock"
    server, token = ipc.listen_sync(path)
    with server:
        server.settimeout(3)
        with socket.create_connection(server.getsockname(), timeout=3) as client:
            client.sendall(b'{"auth":"bad"}\n{"op":"show"}\n')
            with server.accept()[0] as connection:
                assert not ipc.authenticate_sync(connection, token)
        with ipc.connect_local_sync(path, timeout=3) as client:
            client.sendall(b'{"op":"show"}\n')
            with server.accept()[0] as connection:
                assert ipc.authenticate_sync(connection, token)
                with connection.makefile("rb") as stream:
                    assert stream.readline() == b'{"op":"show"}\n'
    ipc.cleanup(path)
    assert not path.exists()


def test_session_pipe_handshake_keeps_creator_until_attachment(tmp_path, monkeypatch):
    from snow_agent.core import agent_live

    released = tmp_path / "released"
    script = """
import json, pathlib, sys
spec = json.loads(sys.stdin.buffer.readline())
print(json.dumps({"accepted": len(spec["prompt"])}), flush=True)
if sys.stdin.buffer.read() == b"":
    pathlib.Path(sys.argv[1]).touch()
"""
    monkeypatch.setattr(ipc, "WINDOWS", True)
    monkeypatch.setattr(
        agent_live, "module_command", lambda _: [sys.executable, "-c", script, str(released)]
    )
    prompt = "雪" * 100_000
    with agent_live.start_host(prompt=prompt) as ready:
        assert ready == {"accepted": len(prompt)}
        assert not released.exists()
    deadline = time.monotonic() + 5
    while not released.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert released.exists()
