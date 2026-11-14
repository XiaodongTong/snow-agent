"""Acceptance tests for failure semantics and no-replay (proposal §5, §8).

The result must distinguish "confirmed finished" from "the transport died and
nobody knows": unknown outcomes never carry an inferred exit code, timeouts
and user interrupts report their cause, and a failed/timeout/interrupted
execution is never silently replayed.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path

import pytest

import conftest
from snow_agent.core.config import ConfigStore
from snow_agent.core.execution import execute
from snow_agent.core.models import ExecutionRequest
from snow_agent.core.ssh_exec import SshExecutor


@pytest.fixture
def host(snow_config: Path):
    store = ConfigStore(snow_config)
    store.add_host("main", "fake-target")
    return next(h for h in store.load().hosts if h.name == "main")


def sh(script: str) -> list[str]:
    return ["/bin/sh", "-c", script]


def test_missing_local_ssh_binary_is_failed_not_started(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))

    store = ConfigStore(snow_config)
    store.add_host("main", "fake-target")
    result = execute(ExecutionRequest(host="main", argv=("true",)), store=store)

    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.exit_code is None
    assert result.transport_exit_code is None
    assert result.error["code"] == "ssh_client_missing"


def test_unregistered_host_is_failed_not_started(
    tmp_path: Path, snow_config: Path
) -> None:
    result = execute(
        ExecutionRequest(host="ghost", argv=("true",)), store=ConfigStore(snow_config)
    )
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.exit_code is None
    assert result.error["code"] == "host_not_found"


def test_disconnect_mid_execution_is_unknown(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "partial")
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=("true",)))

    # No exit record: no inference of success, failure or any exit code.
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.transport_exit_code == 255
    assert result.error["code"] == "transport_failed"
    assert result.error["message"]
    assert any("host test" in step for step in result.error["next_steps"])


def test_transport_failure_does_not_run_the_business_command(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "exit255")
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=("true",)))
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None


def test_exit_record_then_transport_interrupt_keeps_confirmed_result(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "record_then_hang")
    # The timeout must stay comfortably above the spawn chain so the exit
    # record reliably arrives before the kill, but still ends the 60s hang.
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=sh("printf confirmed"), timeout=2.0)
    )
    # The exit record arrived, so the business outcome is confirmed...
    assert (result.status, result.execution, result.exit_code) == (
        "completed",
        "finished",
        0,
    )
    assert result.stdout == "confirmed"
    # ...but the connection was killed, so output completeness is not claimed.
    assert result.output_complete is False
    assert result.transport_exit_code is None
    assert result.error is None


def test_total_timeout_is_unknown_with_timeout_reason(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "hang")
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=("true",), timeout=0.5)
    )
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.transport_exit_code is None
    assert result.error["code"] == "timeout"
    assert result.output_complete is False


def test_user_interrupt_is_unknown_with_interrupt_reason(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "hang")

    def send_sigint() -> None:
        # Comfortably above the process spawn chain under load, so the signal
        # lands while the executor is blocked in proc.wait().
        time.sleep(1.0)
        os.kill(os.getpid(), signal.SIGINT)

    killer = threading.Thread(target=send_sigint, daemon=True)
    killer.start()
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=("true",)))
    killer.join()

    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "interrupted"
    assert result.output_complete is False


@pytest.mark.parametrize("mode", ["run_then_hang_silent"])
def test_failed_outcome_is_never_replayed(
    host,
    pyfake_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    counter = tmp_path / "counter"
    dump = conftest.make_argvdump(tmp_path, counter=counter)
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", mode)

    result = SshExecutor(host).execute(
        # Generous margin so the target really did start (and counted one run)
        # before the timeout kills the local wait under load.
        ExecutionRequest(host="main", argv=(str(dump),), timeout=2.0)
    )
    assert result.status == "unknown"
    # The target ran exactly once; snow-agent never replays a request whose
    # outcome is unconfirmed.
    assert conftest.read_counter(counter) == 1
    assert result.exit_code is None


def test_timeout_next_steps_do_not_prescribe_a_rerun(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "hang")
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=("true",), timeout=0.4)
    )
    steps = " ".join(result.error["next_steps"]).lower()
    assert "check" in steps or "verify" in steps
    assert "re-run" not in steps
    assert "repeat" in steps and "never replays" in steps
