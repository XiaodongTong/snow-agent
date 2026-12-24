"""Paired HTTP routing against a loopback listener and a real task store."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import task_transport
from snow_agent.core.agent_adapters import ProbeResult
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError
from snow_agent.core.task_store import TaskStore
from snow_agent.runtime.pairing_server import PairingHandler, start_listener
from test_delegation_loop import make_repo


@pytest.fixture
def paired_rpc(snow_config: Path, monkeypatch: pytest.MonkeyPatch):
    """Use real HTTP and credentials with a store whose scheduler is idle."""
    monkeypatch.setattr("snow_agent.core.daemon_state.running_pid", lambda _base_dir: 1)
    server = start_listener(0)
    try:
        address = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.pairings.confirm("caller-test", "127.0.0.1")
        ConfigStore().pair_host("main", address, token, paired_ip="127.0.0.1")
        yield address, token
    finally:
        server.shutdown()
        server.server_close()


def rpc_call(op: str, params: dict, request_id: str | None = None) -> dict:
    return task_transport.remote_call("main", op, params, request_id=request_id)


@pytest.mark.usefixtures("paired_rpc")
@pytest.mark.parametrize("target", ["codex", "snow"])
def test_rpc_targets_submit_show_route_over_http(
    tmp_path: Path, monkeypatch, capsys, target: str
) -> None:
    monkeypatch.setattr(
        "snow_agent.core.agent_adapters.probe_target",
        lambda agent: ProbeResult(agent, available=agent == target),
    )
    assert run_cli(["delegate", "targets", "--host", "main", "--json"]) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    assert any(row["agent"] == target and row["available"] for row in targets)

    repo = make_repo(tmp_path / "repo")
    plan = "实现方案：新增 src/feature.py，包含中文注释与验收说明"
    result = rpc_call(
        "submit",
        {"cwd": str(repo), "agent": target, "task_text": plan, "source_path": "./plans/B.md"},
    )
    task_id = result["task_id"]
    assert result["workflow"] == "coding"
    assert result["state"] == "queued"
    if target == "snow":
        assert run_cli(["task", "append", task_id, "--message", "私密", "--host", "main",
                        "--json"]) == 0
        response = json.loads(capsys.readouterr().out)
        assert response["seq"] == 1 and response["delivery"] == "next_round"
        assert "私密" not in str(response)
        assert rpc_call("show", {"task_id": task_id})["addenda"]["pending"] == 1
    task = rpc_call("show", {"task_id": task_id})
    assert task["agent"] == target
    assert task["source_path"] == "./plans/B.md"
    assert task["started_at"] is None and task["terminal_at"] is None
    assert (TaskStore().task_dir(task_id) / "input.md").read_text(encoding="utf-8") == plan


def test_rpc_cancel_list_and_error_routing(
    paired_rpc, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bound-but-unlistening port can leave SYNs unanswered (macOS drops
    # them instead of answering RST); keep each retry attempt short so the
    # unreachable-endpoint path stays fast on every platform.
    monkeypatch.setattr(task_transport, "_RPC_TIMEOUT_S", 1.0)
    repo = make_repo(tmp_path / "repo")
    task_id = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": "queued plan"}
    )["task_id"]

    # Reserve a port without listening throughout the failed call.
    address, token = paired_rpc
    store = ConfigStore()
    with socket.socket() as unlistening:
        unlistening.bind(("127.0.0.1", 0))
        port = unlistening.getsockname()[1]
        store.pair_host("main", f"http://127.0.0.1:{port}", token)
        with pytest.raises(SnowError) as err:
            rpc_call("cancel", {"task_id": task_id})
        assert err.value.code == "daemon_unreachable"
        assert err.value.next_steps

    store.pair_host("main", address, token)
    assert rpc_call("show", {"task_id": task_id})["state"] == "queued"
    assert rpc_call("cancel", {"task_id": task_id})["cancelled_now"] is True

    listing = rpc_call("list", {"cwd": str(repo), "type": "history"})
    assert [(row["task_id"], row["state"]) for row in listing["tasks"]] == [(task_id, "cancelled")]
    assert listing["type"] == "history"
    assert listing["pagination"] == {"limit": 10, "has_more": False, "next_cursor": None}

    with pytest.raises(SnowError) as err:
        rpc_call("show", {"task_id": "t-" + "0" * 16})
    assert err.value.code == "task_not_found"
    with pytest.raises(SnowError) as err:
        rpc_call("resume", {"task_id": task_id})
    assert err.value.code == "invalid_task_state"


@pytest.mark.usefixtures("paired_rpc")
def test_rpc_lost_response_retries_same_request_id(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path / "repo")
    params = {"cwd": str(repo), "agent": "codex", "task_text": "dedup plan"}
    replies = []
    send_json = PairingHandler._json

    def drop_first_response(handler, status, payload):
        replies.append(payload)
        if len(replies) == 1:
            handler.close_connection = True
        else:
            send_json(handler, status, payload)

    # Disconnect after the first submit has been processed by the listener.
    with monkeypatch.context() as patch:
        patch.setattr(PairingHandler, "_json", drop_first_response)
        result = rpc_call("submit", params, request_id="req-dedup-check")
    assert len(replies) == 2
    assert replies[0]["ok"] and replies[0]["state"] == "queued"
    assert replies[0]["task_id"] == result["task_id"]
    assert [row["task_id"] for row in rpc_call("list", {})["tasks"]] == [result["task_id"]]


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
