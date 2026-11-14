"""Regression tests: unknown outcomes keep captured partial output (P0 fix).

When the transport dies or the total timeout fires, the outcome is unknown —
but the output already captured is real business output and must reach the
caller, marked ``output_complete=False``. The local executor's post-kill
drain is bounded so a grandchild inheriting the pipes cannot breach the
total timeout.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from snow_agent.core.config import ConfigStore
from snow_agent.core.local_exec import LocalExecutor
from snow_agent.core.models import ExecutionRequest
from snow_agent.core.ssh_exec import SshExecutor


def sh(script: str) -> list[str]:
    return ["/bin/sh", "-c", script]


@pytest.fixture
def host(snow_config: Path):
    store = ConfigStore(snow_config)
    store.add_host("main", "fake-target")
    return next(h for h in store.load().hosts if h.name == "main")


def test_transport_failure_keeps_partial_output(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "partial")
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=("true",)))
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.stdout == "partial-out"
    assert result.stderr == "partial-err"
    assert result.output_complete is False
    assert result.error["code"] == "transport_failed"


def test_timeout_keeps_partial_stdout(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "run_then_hang_silent")
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=sh("printf kept-out; sleep 30"), timeout=1.0)
    )
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "timeout"
    assert result.stdout == "kept-out"
    assert result.output_complete is False


def test_local_timeout_is_hard_bound_with_grandchild_pipes() -> None:
    # The background sleep inherits the pipes and would block an unbounded
    # drain for 30s; the total wait must stay near timeout + drain deadline.
    started = time.monotonic()
    result = LocalExecutor().execute(
        ExecutionRequest(
            host="local",
            argv=sh("printf partial-out; printf partial-err >&2; sleep 30 &"),
            timeout=1.0,
        )
    )
    elapsed = time.monotonic() - started
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "timeout"
    assert result.stdout == "partial-out"
    assert result.stderr == "partial-err"
    # The grandchild kept the pipes open, so completeness is not claimed.
    assert result.output_complete is False
    assert elapsed < 3.0, f"bounded drain breached the hard bound: {elapsed:.2f}s"


def test_local_timeout_drains_to_clean_eof_when_no_writer_remains() -> None:
    # 'exec' replaces the shell, so the kill ends the only pipe holder: the
    # drain reaches a clean EOF and everything captured is all there is.
    result = LocalExecutor().execute(
        ExecutionRequest(host="local", argv=sh("printf out-before; exec sleep 30"), timeout=0.4)
    )
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.stdout == "out-before"
    assert result.output_complete is True


def test_local_timeout_with_orphan_child_is_incomplete() -> None:
    # A (non-background) child survives the killed parent as an orphan and
    # keeps the pipes open, so more output could still arrive.
    result = LocalExecutor().execute(
        ExecutionRequest(host="local", argv=sh("printf out-before; sleep 30"), timeout=0.4)
    )
    assert result.status == "unknown"
    assert result.stdout == "out-before"
    assert result.output_complete is False
