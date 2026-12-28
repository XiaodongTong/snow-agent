"""End-to-end pairing over the real CLI: two config dirs as two devices.

Device A (callee) starts its daemon with a port through the CLI; device B
(caller) pairs through `host pair`, whose stderr link is confirmed exactly
like the callee's local browser would; B then submits a real delegation over
`--host` and inspects the task. Restarting A's daemon on the same port keeps
the pairing valid without re-pairing, and A's reverse direction stays closed
until it pairs itself.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import test_delegation_loop as loop
from test_delegation_loop import git, make_repo

pytestmark = pytest.mark.e2e

CLI = [sys.executable, "-m", "snow_agent"]


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("127.0.0.1", 1))
        return probe.getsockname()[1]
    finally:
        probe.close()


def run_device(config_dir: Path, *args: str, timeout: float = 60.0):
    env = dict(
        os.environ,
        SNOW_AGENT_CONFIG_DIR=str(config_dir),
        SNOW_TASK_RETRY_DELAYS_S="0.6,1.0",
        SNOW_TASK_REPORT_GRACE_S="2.0",
        SNOW_DAEMON_TICK_S="0.1",
        SNOW_WORKER_POLL_S="0.05",
        SNOW_WORKER_LOCK_RETRY_S="0.5",
    )
    return subprocess.run(
        [*CLI, *args], capture_output=True, text=True, timeout=timeout, env=env
    )


class Device:
    def __init__(self, base: Path, name: str) -> None:
        # Use separate short configuration paths for the two devices.
        short_base = Path(tempfile.mkdtemp(prefix=f"snow-e2e-{name}-", dir="/tmp"))
        self.config_dir = short_base
        self._cleanup_base = short_base

    def run(self, *args: str, timeout: float = 60.0):
        return run_device(self.config_dir, *args, timeout=timeout)

    def run_json(self, *args: str, timeout: float = 60.0) -> dict:
        proc = self.run(*args, "--json", timeout=timeout)
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)


@pytest.fixture
def devices(tmp_path: Path):
    pair = Device(tmp_path, "callee"), Device(tmp_path, "caller")
    yield pair
    # The test body may fail before its own `daemon stop`: guarantee the
    # callee's daemon never outlives the test, even mid-failure.
    _ensure_daemon_stopped(pair[0])
    for device in pair:
        import shutil as _shutil

        _shutil.rmtree(device._cleanup_base, ignore_errors=True)


def _ensure_daemon_stopped(device: Device) -> None:
    """Stop the device daemon and, as a hard fallback, kill its process group.

    `daemon start` spawns the daemon in its own session (start_new_session),
    so the recorded pid is also the process group id and killing the group
    takes down any worker still running a round.
    """
    subprocess.run(
        [*CLI, "daemon", "stop"],
        env=dict(os.environ, SNOW_AGENT_CONFIG_DIR=str(device.config_dir)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    pid_file = device.config_dir / "daemon.pid"
    try:
        pid = int(json.loads(pid_file.read_text())["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if os.name == "nt":
        from snow_agent.core.platform_proc import stop_verified_tree
        stop_verified_tree(pid, json.loads(pid_file.read_bytes()).get("started_at"))
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _pair(callee: Device, caller: Device, address: str, name: str = "main") -> None:
    """Run `host pair` on the caller; confirm via the link it prints."""
    env = dict(os.environ, SNOW_AGENT_CONFIG_DIR=str(caller.config_dir))
    proc = subprocess.Popen(
        [*CLI, "host", "pair", address, name, "--timeout", "30s", "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    link: str | None = None
    deadline = time.monotonic() + 20
    while link is None and time.monotonic() < deadline:
        line = proc.stderr.readline()
        if not line:
            if proc.poll() is not None:
                break  # the CLI died before printing a link
            time.sleep(0.05)
            continue
        match = re.search(r"http://\S+/pair/\S+", line)
        if match:
            link = match.group(0)
    assert link, "the pairing link never appeared on stderr"
    # Confirm as the callee's own browser (loopback + pairing header).
    import urllib.request

    from snow_agent.core.pairing import PAIRING_HEADER

    request = urllib.request.Request(
        f"{link.rstrip('/')}/confirm", data=b"", method="POST",
        headers={PAIRING_HEADER: "1"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
    stdout, _ = proc.communicate(timeout=30)
    assert proc.returncode == 0, stdout
    payload = json.loads(stdout)
    assert payload["ok"] is True
    assert payload["host"]["name"] == "main"
    return payload


def test_two_device_pairing_and_delegation(
    devices, tmp_path: Path, fake_codex_bin: Path
) -> None:
    callee, caller = devices
    port = _free_port()
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    plan = tmp_path / "B.md"
    plan.write_text("实现方案：新增 src/feature.py\n", encoding="utf-8")
    # The fake-codex config must exist in the daemon's inherited environment
    # before the daemon spawns, so its workers can drive the fake agent.
    (tmp_path / "harness").mkdir()
    harness = loop.Harness(callee.config_dir, tmp_path / "harness")

    # Device A starts listening and prints usable addresses.
    result = callee.run_json("daemon", "start", "--port", str(port))
    assert result["started"] is True
    assert result["listening"] is True
    assert result["port"] == port
    assert result["addresses"], "at least one http://<ip>:<port> must be printed"
    for address in result["addresses"]:
        assert re.fullmatch(r"http://[0-9.]+:\d+", address), address

    status = callee.run_json("daemon", "status")
    assert status["listening"] is True and status["port"] == port

    # Device B pairs; its record names the loopback address it dialled.
    _pair(callee, caller, f"http://127.0.0.1:{port}")
    listing = caller.run_json("host", "list")
    assert listing["hosts"] == [
        {"name": "main", "transport": "http", "address": f"http://127.0.0.1:{port}"}
    ]

    # The callee sees the paired device and can inspect it.
    paired = callee.run_json("host", "paired")
    assert [p["name"] for p in paired["pairings"]] == ["main"]

    # Delegation and task operations flow over --host.
    harness.add_project(repo)
    submit = caller.run_json(
        "delegate", "submit", "--host", "main", "--cwd", str(repo),
        "--agent", "codex", "--title", "implement the plan",
        "--file", str(plan),
    )
    task_id = submit["task_id"]
    assert submit["project"] == str(repo)
    assert submit["title"] == "implement the plan"  # RPC passthrough end to end

    deadline = time.monotonic() + 90
    final = None
    while time.monotonic() < deadline:
        view = caller.run_json("task", "show", task_id, "--host", "main")
        if view["task"]["state"] == "completed":
            final = view["task"]
            break
        time.sleep(1.0)
    assert final, "the delegated task did not complete over the pairing"
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)
    assert git("status", "--porcelain", cwd=repo) == ""
    assert final["source_path"] == str(plan)
    assert final["started_at"] and final["terminal_at"]

    # Reverse direction stays closed: the callee cannot call the caller.
    reverse = callee.run("task", "list", "--host", "main", "--json")
    assert reverse.returncode == 1
    payload = json.loads(reverse.stdout)
    assert payload["error"]["code"] == "host_not_found"

    # Restart the daemon on the same port: the pairing survives, no re-pair.
    assert callee.run_json("daemon", "stop")["stopped"] is True
    gone = caller.run("task", "list", "--host", "main", "--json")
    assert gone.returncode == 1
    assert json.loads(gone.stdout)["error"]["code"] == "daemon_unreachable"

    assert callee.run_json("daemon", "start", "--port", str(port))["started"] is True
    tasks = caller.run_json("task", "list", "--host", "main", "--type", "history")
    row = next(task for task in tasks["tasks"] if task["task_id"] == task_id)
    for field in ("source_path", "started_at", "terminal_at"):
        assert row[field] == final[field]

    # Unpair on the callee: the very next call from B is rejected.
    assert callee.run_json("host", "unpair", "main")["removed"] == "main"
    rejected = caller.run("task", "list", "--host", "main", "--json")
    assert rejected.returncode == 1
    payload = json.loads(rejected.stdout)
    assert payload["error"]["code"] == "pairing_rejected"

    callee.run_json("daemon", "stop")
