"""Acceptance tests for the execution result protocol.

Covers the outcome matrix of the local executor: business exit codes 0 /
non-0 / 255, preparation failures, binary output, concurrent large output,
truncation at the capture cap, text-mode stream fidelity and the one-object
JSON contract on stdout.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

from snow_agent.cli.app import run_cli
from snow_agent.core.local_exec import LocalExecutor
from snow_agent.core.models import RESULT_SCHEMA_VERSION, ExecutionRequest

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


def python(script: str) -> list[str]:
    return [sys.executable, "-X", "utf8", "-c", "import sys; " + script]


def run(argv: list[str], **kwargs):
    return LocalExecutor().execute(ExecutionRequest(host="local", argv=argv, **kwargs))


def test_business_exit_codes_0_nonzero_and_255() -> None:
    zero = run(python("sys.exit(0)"))
    assert (zero.status, zero.execution, zero.exit_code) == ("completed", "finished", 0)
    assert zero.error is None

    four = run(python("sys.exit(4)"))
    assert (four.status, four.execution, four.exit_code) == ("failed", "finished", 4)
    assert four.error is None

    bailout = run(python("sys.exit(255)"))
    assert (bailout.status, bailout.execution, bailout.exit_code) == (
        "failed",
        "finished",
        255,
    )
    assert bailout.transport_exit_code is None


def test_json_result_contract_fields() -> None:
    result = run(python("sys.exit(0)"))
    payload = result.to_dict()
    missing = RESULT_FIELDS - set(payload)
    assert not missing, f"result JSON is missing contract fields: {missing}"
    assert payload["schema_version"] == RESULT_SCHEMA_VERSION


def test_preparation_failures_are_not_started() -> None:
    cwd = run(("true",), cwd="/definitely/not/on/target")
    assert (cwd.status, cwd.execution) == ("failed", "not_started")
    assert cwd.exit_code is None
    assert cwd.error["code"] == "cwd_not_found"

    missing = run(("no-such-program-xyz",))
    assert (missing.status, missing.execution) == ("failed", "not_started")
    assert missing.error["code"] == "executable_not_found"


def test_stderr_without_trailing_newline() -> None:
    result = run(python("sys.stderr.write('no-newline'); sys.exit(5)"))
    assert result.exit_code == 5
    assert result.stderr == "no-newline"


def test_binary_output_uses_base64_marker_on_both_streams() -> None:
    result = run(
        python(
            "sys.stdout.buffer.write(bytes([0,255,254,253])); "
            "sys.stderr.buffer.write(bytes([255,0]))"
        )
    )
    assert result.exit_code == 0
    assert result.stdout_encoding == "base64"
    assert base64.b64decode(result.stdout) == b"\x00\xff\xfe\xfd"
    assert result.stderr_encoding == "base64"
    assert base64.b64decode(result.stderr) == b"\xff\x00"


def test_utf8_multibyte_output_stays_utf8() -> None:
    result = run(python("sys.stdout.write('中文输出')"))
    assert result.stdout_encoding == "utf-8"
    assert result.stdout == "中文输出"
    assert result.stdout_truncated is False


def test_concurrent_large_output_does_not_deadlock() -> None:
    result = run(
        python(
            r"data = '\n'.join(map(str, range(1, 200001))).encode(); "
            "sys.stdout.buffer.write(data); sys.stderr.buffer.write(data)"
        ),
        timeout=60,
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


def test_text_mode_passes_streams_through(tmp_path: Path, snow_config: Path, capsys) -> None:
    code = run_cli(
        ["exec", "--", *python("sys.stdout.write('text-out'); sys.stderr.write('text-err')")]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "text-out"
    assert captured.err == "text-err"


def test_json_mode_stdout_is_exactly_one_object(
    tmp_path: Path, snow_config: Path, capsys
) -> None:
    code = run_cli(["exec", "--json", "--", *python("sys.stdout.write('out')")])
    captured = capsys.readouterr()
    assert code == 0
    # Only one JSON object on stdout, no progress or help mixed in.
    assert captured.out.lstrip().startswith("{")
    payload = json.loads(captured.out)
    assert payload["stdout"] == "out"
    assert set(RESULT_FIELDS) <= set(payload)
