"""SSH transport contract for delegation RPC (simulated, no real network).

Covers the proposal's transport acceptance: structured request encoding
(UTF-8 plan text as data, never in a shell line), target-side routing of
submit/list/show/cancel/resume, retry with the same request id after a lost
response (the target deduplicates through the idempotency store), error
classification for invalid requests, the request size limit, and that a
failed transport never mutates remote business state.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest

import test_delegation_loop as loop
from snow_agent.core import task_transport
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError
from test_delegation_loop import git, make_repo


@pytest.fixture
def rpc(tmp_path: Path, pyfake_bin: Path, fake_codex_bin: Path, monkeypatch) -> loop.Harness:
    """One isolated deployment reachable through the fake ssh transport."""
    config_dir = Path(
        f"/tmp/snow-agent-rpc-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    )
    config_dir.mkdir(parents=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    workdir = tmp_path / "rpc"
    workdir.mkdir()
    env = loop.Harness(config_dir, workdir)
    # the fake ssh executes the remote command through /bin/sh, so the
    # wrapper's `command -v snow-agent` needs a shim re-entering this venv
    shim_dir = tmp_path / "cli-shim"
    shim_dir.mkdir()
    shim = shim_dir / "snow-agent"
    shim.write_text(
        f"#!{sys.executable}\nfrom snow_agent.entrypoints.cli import main\n"
        "import sys\nsys.exit(main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    shim.chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    ConfigStore().add_host("main", "user@mainhost.test")
    env.start_daemon()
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


def test_rpc_submit_show_route_over_fake_ssh(rpc: loop.Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    rpc.add_project(repo)
    plan = "实现方案：新增 src/feature.py，包含中文注释与验收说明"
    result = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": plan}
    )
    assert result["state"] == "queued"
    assert result["workflow"] == "code-change"
    task_id = result["task_id"]

    # the plan travels as UTF-8 data and lands byte-exact in the snapshot
    input_path = (
        Path(os.environ["SNOW_AGENT_CONFIG_DIR"]) / "tasks" / task_id / "input.md"
    )
    assert input_path.read_text(encoding="utf-8") == plan

    final = wait_show(rpc, task_id, ("completed",))
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)
    assert git("rev-parse", "HEAD", cwd=repo) != baseline


def test_rpc_cancel_list_and_error_routing(rpc: loop.Harness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo, implement_steps=["hang"])
    task_id = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": "hang plan"}
    )["task_id"]
    wait_show(rpc, task_id, ("running",))

    result = rpc_call("cancel", {"task_id": task_id})
    assert result["cancelled_now"] is False  # running: intent recorded remotely
    assert wait_show(rpc, task_id, ("cancelled",))["state"] == "cancelled"

    # list routes to the target and filters by the normalized project cwd
    tasks = rpc_call("list", {"cwd": str(repo)})["tasks"]
    assert [t["task_id"] for t in tasks] == [task_id]
    assert tasks[0]["state"] == "cancelled"

    # remote errors pass through the transport with their original codes
    with pytest.raises(SnowError) as err:
        rpc_call("show", {"task_id": "t-" + "0" * 16})
    assert err.value.code == "task_not_found"
    with pytest.raises(SnowError) as err:
        rpc_call("resume", {"task_id": task_id})
    assert err.value.code == "invalid_task_state"


def test_rpc_submit_without_daemon_passes_error_through(
    tmp_path: Path, pyfake_bin: Path, monkeypatch
) -> None:
    """No daemon on the target: the RPC error is the target's own diagnosis."""
    config_dir = tmp_path / "cfg"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    shim_dir = tmp_path / "cli-shim"
    shim_dir.mkdir()
    shim = shim_dir / "snow-agent"
    shim.write_text(
        f"#!{sys.executable}\nfrom snow_agent.entrypoints.cli import main\n"
        "import sys\nsys.exit(main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    shim.chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    ConfigStore().add_host("main", "user@mainhost.test")
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(SnowError) as err:
        rpc_call(
            "submit", {"cwd": str(repo), "agent": "codex", "task_text": "plan"}
        )
    assert err.value.code == "daemon_not_running"
    assert err.value.next_steps  # target-side recovery hints survive transport


# ---- retry after lost response -------------------------------------------------


def test_rpc_lost_response_retries_same_request_id(
    rpc: loop.Harness, tmp_path: Path, monkeypatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo)
    counter = tmp_path / "ssh-calls.txt"
    monkeypatch.setenv("SNOW_FAKE_SSH_CALLS", str(counter))
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "drop_first_response")
    request_id = "req-dedup-check"
    params = {"cwd": str(repo), "agent": "codex", "task_text": "dedup plan"}

    result = rpc_call("submit", params, request_id=request_id)
    assert result["state"] == "queued"
    # exactly two transport attempts: the lost response and the retry
    assert counter.read_text().strip() == "2"

    # the first attempt did persist the task; the retry resolved the same one
    tasks = rpc_call("list", {})["tasks"]
    assert [t["task_id"] for t in tasks] == [result["task_id"]]

    wait_show(rpc, result["task_id"], ("completed",))
    again = rpc_call("submit", params, request_id=request_id)
    assert again["task_id"] == result["task_id"]


def test_rpc_transport_failure_leaves_task_state_untouched(
    rpc: loop.Harness, tmp_path: Path, monkeypatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    rpc.add_project(repo, implement_steps=["hang"])
    task_id = rpc_call(
        "submit", {"cwd": str(repo), "agent": "codex", "task_text": "hang plan"}
    )["task_id"]
    wait_show(rpc, task_id, ("running",))

    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "exit255")
    with pytest.raises(SnowError) as err:
        rpc_call("cancel", {"task_id": task_id})
    assert err.value.code == "transport_failed"

    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "run")
    assert wait_show(rpc, task_id, ("running",))["state"] == "running"

    # the same operation succeeds once the transport works again
    rpc_call("cancel", {"task_id": task_id})
    assert wait_show(rpc, task_id, ("cancelled",))["state"] == "cancelled"


# ---- error classification and request limits -----------------------------------


def _serve(raw: str) -> dict:
    return task_transport.serve_rpc(stdin=io.StringIO(raw), stdout=io.StringIO())


def test_rpc_server_error_classification() -> None:
    assert _serve("not json")["error"]["code"] == "rpc_request_invalid"
    assert (
        _serve(
            json.dumps(
                {"schema_version": 2, "op": "list", "request_id": "r", "params": {}}
            )
        )["error"]["code"]
        == "rpc_request_invalid"
    )
    assert (
        _serve(
            json.dumps(
                {"schema_version": 1, "op": 123, "request_id": "r", "params": {}}
            )
        )["error"]["code"]
        == "rpc_request_invalid"
    )
    assert (
        _serve(
            json.dumps(
                {
                    "schema_version": 1,
                    "op": "list",
                    "request_id": "r",
                    "params": "not-a-dict",
                }
            )
        )["error"]["code"]
        == "rpc_request_invalid"
    )
    assert (
        _serve(
            json.dumps(
                {"schema_version": 1, "op": "bogus", "request_id": "r", "params": {}}
            )
        )["error"]["code"]
        == "rpc_unknown_op"
    )


def test_rpc_oversized_request_rejected() -> None:
    oversized = "x" * (task_transport._MAX_RPC_REQUEST_BYTES + 1)
    response = _serve(oversized)
    assert response["ok"] is False
    assert response["error"]["code"] == "rpc_request_invalid"
    # exactly at the limit the request is parsed (and fails dispatch, not size)
    at_limit = "x" * task_transport._MAX_RPC_REQUEST_BYTES
    response = _serve(at_limit)
    assert response["error"]["code"] == "rpc_request_invalid"  # invalid JSON


def test_rpc_client_rejects_unknown_op() -> None:
    with pytest.raises(SnowError) as err:
        task_transport.remote_call("main", "nope", {})
    assert err.value.code == "rpc_unknown_op"
