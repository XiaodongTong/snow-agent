"""Paired HTTP transport contract for delegation RPC (loopback, no fake shims).

Covers the proposal's transport acceptance over the real listener: plan text
travels as UTF-8 request data, target-side routing of
submit/list/show/cancel/resume, retry with the same request id after a lost
response (the target deduplicates through the idempotency store), error
classification for invalid requests, the paired operation whitelist, and that
a failed transport never mutates remote business state.
"""

from __future__ import annotations

import os
import shutil
import socket
import threading
import time
from pathlib import Path

import pytest

import test_delegation_loop as loop
from snow_agent.core import task_transport
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError
from snow_agent.core.pairing import PAIRING_HEADER
from test_delegation_loop import git, make_repo

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


@pytest.fixture
def rpc(tmp_path: Path, fake_codex_bin: Path, monkeypatch) -> loop.Harness:
    """One isolated deployment served by its own daemon's LAN listener."""
    # A short path: the task IPC socket must stay under the unix limit.
    config_dir = loop.make_short_config_dir("snow-rpc-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    loop.inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "rpc"
    workdir.mkdir()
    env = loop.Harness(config_dir, workdir)
    port = _free_port()
    from snow_agent.core import services

    result = services.daemon_start(port)
    assert result.get("started") or result.get("already_running"), result
    address = f"http://127.0.0.1:{port}"

    # Pair the caller name against this very listener, programmatically
    # confirming on the callee side exactly like its local browser would.
    import urllib.request

    from snow_agent.core.pairing import initiate_pairing, poll_pairing

    reply = initiate_pairing(address, "caller-test")
    request = urllib.request.Request(
        f"{address}/pair/{reply['pairing_code']}/confirm",
        data=b"",
        method="POST",
        headers={PAIRING_HEADER: "1"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
    token = poll_pairing(address, reply["pairing_code"])["token"]
    ConfigStore().pair_host("main", address, token, paired_ip="127.0.0.1")
    yield env
    env.stop_daemon()
    shutil.rmtree(config_dir, ignore_errors=True)


def rpc_call(op: str, params: dict, request_id: str | None = None) -> dict:
    return task_transport.remote_call("main", op, params, request_id=request_id)


def wait_show(rpc: loop.Harness, task_id: str, states, timeout_s: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        last = rpc_call("show", {"task_id": task_id})
        if last["state"] in states:
            return last
        time.sleep(0.5)
    raise AssertionError(
        f"task {task_id} did not reach {states} over the transport; last: {last}"
    )


# ---- routing -------------------------------------------------------------------


def test_rpc_submit_show_route_over_http(rpc: loop.Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    rpc.add_project(repo)
    plan = "实现方案：新增 src/feature.py，包含中文注释与验收说明"
    result = rpc_call(
        "submit",
        {"cwd": str(repo), "agent": "codex", "task_text": plan,
         "source_path": "./plans/B.md"},
    )
    assert result["state"] == "queued"
    assert result["workflow"] == "coding"
    assert result["source_path"] == "./plans/B.md"  # kept exactly as typed
    assert result["started_at"] is None and result["terminal_at"] is None
    task_id = result["task_id"]

    # the plan travels as UTF-8 data and lands byte-exact in the snapshot
    input_path = (
        Path(os.environ["SNOW_AGENT_CONFIG_DIR"])
        / "tasks"
        / task_id
        / "input.md"
    )
    assert input_path.read_text(encoding="utf-8") == plan

    final = wait_show(rpc, task_id, ("completed",))
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)
    assert git("rev-parse", "HEAD", cwd=repo) != baseline
    # the paired path keeps the plan path and records first start / terminal end
    assert final["source_path"] == "./plans/B.md"
    assert final["started_at"] and final["terminal_at"]
    # a paired history row carries the same fields (the task is terminal)
    listing = rpc_call("list", {"cwd": str(repo), "type": "history"})
    row = next(t for t in listing["tasks"] if t["task_id"] == task_id)
    assert row["source_path"] == "./plans/B.md"
    assert row["started_at"] == final["started_at"]
    assert row["terminal_at"] == final["terminal_at"]


def test_rpc_cancel_list_and_error_routing(rpc: loop.Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo, implement_steps=["hang"])
    task_id = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": "hang plan"}
    )["task_id"]
    wait_show(rpc, task_id, ("running",))

    result = rpc_call("cancel", {"task_id": task_id})
    assert result["accepted"] is True  # running: stop request recorded remotely
    assert wait_show(rpc, task_id, ("cancelled",))["state"] == "cancelled"

    # list routes to the target and filters by the normalized project cwd;
    # the history view serves the terminal row and the pagination object
    # travels end to end over HTTP
    listing = rpc_call("list", {"cwd": str(repo), "type": "history"})
    tasks = listing["tasks"]
    assert [t["task_id"] for t in tasks] == [task_id]
    assert tasks[0]["state"] == "cancelled"
    assert listing["type"] == "history"
    assert listing["pagination"] == {
        "limit": 10, "has_more": False, "next_cursor": None,
    }

    # remote errors pass through the transport with their original codes
    with pytest.raises(SnowError) as err:
        rpc_call("show", {"task_id": "t-" + "0" * 16})
    assert err.value.code == "task_not_found"
    with pytest.raises(SnowError) as err:
        rpc_call("resume", {"task_id": task_id})
    assert err.value.code == "invalid_task_state"


def test_rpc_unreachable_daemon_is_structured(
    snow_config: Path, monkeypatch
) -> None:
    """Nothing listening at the paired address: actionable transport error."""
    dead_port = _free_port()
    ConfigStore().pair_host("main", f"http://127.0.0.1:{dead_port}", "tok")
    with pytest.raises(SnowError) as err:
        task_transport.remote_call("main", "list", {})
    assert err.value.code == "daemon_unreachable"
    assert err.value.next_steps  # recovery hints survive transport


# ---- retry after lost response -------------------------------------------------


class DropFirstProxy:
    """Forwards a fixed port to the target; kills the first connection."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.connections = 0
        self.lock = threading.Lock()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                self.connections += 1
                drop = self.connections == 1
            threading.Thread(
                target=self._forward, args=(client, drop), daemon=True
            ).start()

    def _forward(self, client: socket.socket, drop: bool) -> None:
        try:
            if drop:
                client.recv(65536)  # swallow one whole request...
                client.close()  # ...and answer nothing: a lost response
                return
            upstream = socket.create_connection(("127.0.0.1", self.target_port), 5)
            plugs = [
                threading.Thread(
                    target=self._plug, args=(client, upstream), daemon=True
                ),
                threading.Thread(
                    target=self._plug, args=(upstream, client), daemon=True
                ),
            ]
            for plug in plugs:
                plug.start()
            for plug in plugs:
                plug.join()
        except OSError:
            pass

    @staticmethod
    def _plug(source: socket.socket, sink: socket.socket) -> None:
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                sink.sendall(data)
        except OSError:
            pass
        finally:
            try:
                sink.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def close(self) -> None:
        self.sock.close()


def test_rpc_lost_response_retries_same_request_id(
    rpc: loop.Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo)
    address = ConfigStore().show_host("main")["address"]
    target_port = int(address.rsplit(":", 1)[1])
    proxy = DropFirstProxy(target_port)
    token = ConfigStore().load().hosts[0].token
    ConfigStore().pair_host("proxied", f"http://127.0.0.1:{proxy.port}", token)
    try:
        request_id = "req-dedup-check"
        params = {"cwd": str(repo), "agent": "codex", "task_text": "dedup plan"}

        result = task_transport.remote_call(
            "proxied", "submit", params, request_id=request_id
        )
        assert result["state"] == "queued"
        # exactly two transport attempts: the lost response and the retry
        assert proxy.connections == 2

        # the first attempt did persist the task; the retry resolved the same one
        tasks = task_transport.remote_call("proxied", "list", {})["tasks"]
        assert [t["task_id"] for t in tasks] == [result["task_id"]]

        wait_show(rpc, result["task_id"], ("completed",))
        again = task_transport.remote_call(
            "proxied", "submit", params, request_id=request_id
        )
        assert again["task_id"] == result["task_id"]
    finally:
        proxy.close()


def test_rpc_transport_failure_leaves_task_state_untouched(
    rpc: loop.Harness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo, implement_steps=["hang"])
    task_id = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": "hang plan"}
    )["task_id"]
    wait_show(rpc, task_id, ("running",))

    # Point the host record at a dead address: transport fails, nothing changes.
    dead_port = _free_port()
    store = ConfigStore()
    real = store.show_host("main")
    token = store.load().hosts[0].token
    ConfigStore().pair_host("main", f"http://127.0.0.1:{dead_port}", token)
    try:
        with pytest.raises(SnowError) as err:
            rpc_call("cancel", {"task_id": task_id})
        assert err.value.code == "daemon_unreachable"
    finally:
        ConfigStore().pair_host("main", real["address"], token)

    assert wait_show(rpc, task_id, ("running",))["state"] == "running"

    # the same operation succeeds once the transport works again
    rpc_call("cancel", {"task_id": task_id})
    assert wait_show(rpc, task_id, ("cancelled",))["state"] == "cancelled"


# ---- error classification and op whitelist -----------------------------------


def test_rpc_server_error_classification() -> None:
    allowed = task_transport.REMOTE_OPS
    response = task_transport.dispatch_rpc_request(
        "not json", allowed_ops=allowed
    )
    assert response["error"]["code"] == "rpc_request_invalid"
    response = task_transport.dispatch_rpc_request(
        {"schema_version": 2, "op": "list", "request_id": "r", "params": {}},
        allowed_ops=allowed,
    )
    assert response["error"]["code"] == "rpc_request_invalid"
    response = task_transport.dispatch_rpc_request(
        {"schema_version": 1, "op": 123, "request_id": "r", "params": {}},
        allowed_ops=allowed,
    )
    assert response["error"]["code"] == "rpc_request_invalid"
    response = task_transport.dispatch_rpc_request(
        {"schema_version": 1, "op": "list", "request_id": "r", "params": "x"},
        allowed_ops=allowed,
    )
    assert response["error"]["code"] == "rpc_request_invalid"
    response = task_transport.dispatch_rpc_request(
        {"schema_version": 1, "op": "bogus", "request_id": "r", "params": {}},
        allowed_ops=allowed,
    )
    assert response["error"]["code"] == "rpc_op_not_allowed"


def test_rpc_oversized_request_rejected_before_sending(snow_config: Path) -> None:
    ConfigStore().pair_host("main", "http://127.0.0.1:1", "tok")
    with pytest.raises(SnowError) as err:
        task_transport.remote_call(
            "main", "submit", {"task_text": "x" * (task_transport._MAX_RPC_REQUEST_BYTES + 1)}
        )
    assert err.value.code == "invalid_task_input"


def test_rpc_client_rejects_unknown_and_remote_forbidden_ops(
    snow_config: Path,
) -> None:
    ConfigStore().pair_host("main", "http://127.0.0.1:1", "tok")
    with pytest.raises(SnowError) as err:
        task_transport.remote_call("main", "nope", {})
    assert err.value.code == "rpc_unknown_op" or err.value.code == "rpc_op_not_allowed"
    # models stays a local-only operation over pairings
    with pytest.raises(SnowError) as err:
        task_transport.remote_call("main", "models", {"agent": "codex"})
    assert err.value.code == "rpc_op_not_allowed"
    assert "delegate models" in " ".join(err.value.next_steps)
