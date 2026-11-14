"""Baseline tests for the local executor."""

from __future__ import annotations

import pytest

from snow_agent.core.errors import SnowError
from snow_agent.core.local_exec import LocalExecutor
from snow_agent.core.models import ExecutionRequest, validate_target_argv

SH = "/bin/sh"


def run(argv, **kwargs) -> object:
    request = ExecutionRequest(host="local", argv=tuple(argv), **kwargs)
    return LocalExecutor().execute(request)


def test_exit_zero_is_completed() -> None:
    result = run([SH, "-c", "exit 0"])
    assert (result.status, result.execution, result.exit_code) == ("completed", "finished", 0)
    assert result.output_complete is True
    assert result.error is None


def test_business_exit_code_is_preserved() -> None:
    result = run([SH, "-c", "exit 7"])
    assert (result.status, result.execution, result.exit_code) == ("failed", "finished", 7)
    assert result.error is None


def test_stdout_and_stderr_are_separated() -> None:
    result = run([SH, "-c", "printf out1; printf err1 >&2; printf out2"])
    assert result.stdout == "out1out2"
    assert result.stderr == "err1"
    assert (result.stdout_raw, result.stderr_raw) == (b"out1out2", b"err1")


def test_stdin_is_forwarded_with_eof() -> None:
    result = run([SH, "-c", "cat"], stdin=b"payload")
    assert result.stdout == "payload"


def test_cwd_is_used() -> None:
    result = run([SH, "-c", "pwd"], cwd="/tmp")
    assert result.stdout.rstrip().endswith("/tmp")


def test_missing_cwd_is_not_started() -> None:
    result = run([SH, "-c", "true"], cwd="/definitely/not/here")
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.exit_code is None
    assert result.error["code"] == "cwd_not_found"


def test_missing_executable_is_not_started() -> None:
    result = run(["definitely-not-a-program-xyz"])
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "executable_not_found"


def test_empty_argv_is_invalid() -> None:
    result = run([])
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "invalid_arguments"


def test_nul_in_argv_is_invalid() -> None:
    result = run(["printf", "a\x00b"])
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "invalid_argument_encoding"


def test_timeout_is_unknown() -> None:
    result = run([SH, "-c", "sleep 5"], timeout=0.4)
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "timeout"


def test_validation_rejects_before_start() -> None:
    with pytest.raises(SnowError):
        validate_target_argv(())
