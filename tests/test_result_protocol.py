"""Acceptance tests for the SSH result protocol (proposal §8, §4).

Covers the full outcome matrix of the wrapper control records: business exit
codes 0 / non-0 / 255, preparation failures, records split across pipe chunks,
stderr without a trailing newline, binary output, concurrent large output,
truncation with continued draining, and the guarantee that control records
never leak into the returned business streams.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core.config import ConfigStore
from snow_agent.core.models import RESULT_SCHEMA_VERSION, ExecutionRequest
from snow_agent.core.ssh_exec import SshExecutor

RESULT_FIELDS = {
    "schema_version",
    "host",
    "status",
    "execution",
    "exit_code",
    "transport_exit_code",
    "stdout",
    "stderr",
    "stdout_encoding",
    "stderr_encoding",
    "stdout_truncated",
    "stderr_truncated",
    "output_complete",
    "duration_ms",
    "error",
}


@pytest.fixture
def host(snow_config: Path):
    store = ConfigStore(snow_config)
    store.add_host("main", "fake-target")
    return next(h for h in store.load().hosts if h.name == "main")


def sh(script: str) -> list[str]:
    return ["/bin/sh", "-c", script]


def test_business_exit_codes_0_nonzero_and_255(host, pyfake_bin: Path) -> None:
    zero = SshExecutor(host).execute(ExecutionRequest(host="main", argv=sh("exit 0")))
    assert (zero.status, zero.execution, zero.exit_code) == ("completed", "finished", 0)
    assert zero.error is None

    four = SshExecutor(host).execute(ExecutionRequest(host="main", argv=sh("exit 4")))
    assert (four.status, four.execution, four.exit_code) == ("failed", "finished", 4)
    assert four.error is None

    bailout = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=sh("exit 255"))
    )
    # 255 is a legal business exit code when the record confirms it.
    assert (bailout.status, bailout.execution, bailout.exit_code) == (
        "failed",
        "finished",
        255,
    )
    assert bailout.transport_exit_code == 255


def test_json_result_contract_fields(host, pyfake_bin: Path) -> None:
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=sh("exit 0")))
    payload = result.to_dict()
    missing = RESULT_FIELDS - set(payload)
    assert not missing, f"result JSON is missing contract fields: {missing}"
    assert payload["schema_version"] == RESULT_SCHEMA_VERSION


def test_preparation_failures_are_not_started(host, pyfake_bin: Path) -> None:
    cwd = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=("true",), cwd="/definitely/not/on/target")
    )
    assert (cwd.status, cwd.execution) == ("failed", "not_started")
    assert cwd.exit_code is None
    assert cwd.error["code"] == "remote_cwd_unavailable"

    missing = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=("no-such-program-xyz",))
    )
    assert (missing.status, missing.execution) == ("failed", "not_started")
    assert missing.error["code"] == "remote_executable_not_found"


def test_control_record_split_across_pipe_chunks(
    host, pyfake_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "splitrec")
    result = SshExecutor(host).execute(
        ExecutionRequest(
            host="main",
            argv=sh("printf 'biz-out'; printf 'biz-err' >&2; exit 3"),
        )
    )
    assert (result.status, result.execution, result.exit_code) == (
        "failed",
        "finished",
        3,
    )
    assert result.stdout == "biz-out"
    # The record arrived one byte at a time and was still fully removed.
    assert result.stderr == "biz-err"
    assert "__SNOW_CTL__" not in result.stderr
    assert result.output_complete is True


def test_stderr_without_trailing_newline(host, pyfake_bin: Path) -> None:
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=sh("printf 'no-newline' >&2; exit 5"))
    )
    assert result.exit_code == 5
    assert result.stderr == "no-newline"
    assert "__SNOW_CTL__" not in result.stderr


def test_binary_output_uses_base64_marker_on_both_streams(
    host, pyfake_bin: Path
) -> None:
    result = SshExecutor(host).execute(
        ExecutionRequest(
            host="main",
            argv=sh("printf '\\000\\377\\376\\375'; printf '\\377\\000' >&2"),
        )
    )
    assert result.exit_code == 0
    assert result.stdout_encoding == "base64"
    assert base64.b64decode(result.stdout) == b"\x00\xff\xfe\xfd"
    assert result.stderr_encoding == "base64"
    assert base64.b64decode(result.stderr) == b"\xff\x00"


def test_utf8_multibyte_output_stays_utf8(host, pyfake_bin: Path) -> None:
    result = SshExecutor(host).execute(
        ExecutionRequest(host="main", argv=sh("printf '中文输出'"))
    )
    assert result.stdout_encoding == "utf-8"
    assert result.stdout == "中文输出"
    assert result.stdout_truncated is False


def test_concurrent_large_output_does_not_deadlock(host, pyfake_bin: Path) -> None:
    result = SshExecutor(host).execute(
        ExecutionRequest(
            host="main",
            argv=sh("seq 1 200000; seq 1 200000 >&2"),
            timeout=60,
        )
    )
    # A hang would surface as a timeout result; a real deadlock hangs the test.
    assert (result.status, result.execution, result.exit_code) == (
        "completed",
        "finished",
        0,
    )
    assert result.stdout.startswith("1\n")
    assert result.stderr.startswith("1\n")
    # Both streams exceeded the default 1 MiB capture cap and were truncated
    # at the cap instead of blocking the writer or the executor.
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True
    assert len(result.stdout.encode("utf-8")) <= 1_048_576
    assert len(result.stderr.encode("utf-8")) <= 1_048_576
    assert result.output_complete is True


def test_truncation_marks_appear_and_process_drains_to_completion(
    host, pyfake_bin: Path
) -> None:
    limited = SshExecutor(host, output_limit=1000)
    result = limited.execute(
        ExecutionRequest(host="main", argv=sh("seq 1 5000; seq 1 5000 >&2"))
    )
    assert (result.status, result.execution) == ("completed", "finished")
    assert len(result.stdout) == 1000
    assert result.stdout_truncated is True
    assert len(result.stderr) == 1000
    assert result.stderr_truncated is True


def test_control_records_never_appear_in_text_mode_output(
    tmp_path: Path, snow_config: Path, pyfake_bin: Path, capsys
) -> None:
    # Text mode: the caller's stdout/stderr must stay free of protocol lines.
    code = run_cli(
        ["exec", "--", "/bin/sh", "-c", "printf text-out; printf text-err >&2"]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "text-out"
    assert captured.err == "text-err"
    assert "__SNOW_CTL__" not in captured.out + captured.err


def test_alien_control_record_lines_stay_business_output(
    host, pyfake_bin: Path
) -> None:
    # Record-shaped lines with a different correlation id are business data.
    script = (
        "printf '__SNOW_CTL__/1 %032d exit 0\\n' 0 >&2; "
        "printf '__SNOW_CTL__/1 bogus payload\\n' >&2; exit 2"
    )
    result = SshExecutor(host).execute(ExecutionRequest(host="main", argv=sh(script)))
    assert result.exit_code == 2
    assert "__SNOW_CTL__/1 00000000000000000000000000000000 exit 0" in result.stderr
    assert "__SNOW_CTL__/1 bogus payload" in result.stderr


def test_json_mode_stdout_is_exactly_one_object(
    tmp_path: Path, snow_config: Path, pyfake_bin: Path, capsys
) -> None:
    run_cli(["host", "add", "main", "--json", "--ssh", "fake-target"])
    capsys.readouterr()
    code = run_cli(
        ["exec", "--host", "main", "--json", "--", "/bin/sh", "-c", "printf out"]
    )
    captured = capsys.readouterr()
    assert code == 0
    # Only one JSON object on stdout, no progress or help mixed in.
    assert captured.out.lstrip().startswith("{")
    payload = json.loads(captured.out)
    assert payload["stdout"] == "out"
    assert set(RESULT_FIELDS) <= set(payload)
