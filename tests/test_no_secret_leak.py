"""Acceptance tests for credential and content hygiene (proposal §4, §8).

Markers planted in argv, stdin and business output may only reappear in the
sanctioned result fields (stdout/stderr). Diagnostics logs carry correlation
id, host alias, stage, duration and error code only; the configuration file
stores no credentials and no command content.

Log lines are captured at file-descriptor level (capfd) because the logging
handler binds a stderr object created earlier in the process lifetime; fd
capture sees every byte regardless of which Python object wrote it.
"""

from __future__ import annotations

import io
import json
import logging
import types
from pathlib import Path

import pytest

from snow_agent.cli import app as cli_app
from snow_agent.cli.app import run_cli

ARGV_MARKER = "SECRET-MARKER-ARGV"
STDIN_MARKER = "SECRET-MARKER-STDIN"
STDOUT_MARKER = "SECRET-MARKER-STDOUT"
STDERR_MARKER = "SECRET-MARKER-STDERR"


class _LogBuffer:
    """In-memory view of the diagnostics log lines for one test."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    def text(self) -> str:
        return self._stream.getvalue()

    def lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if line.strip()]


@pytest.fixture
def log_capture():
    """Capture snow_agent diagnostics at INFO into a dedicated buffer.

    A fresh handler with the production formatter replaces whatever handlers
    earlier tests may have left behind (they can hold closed stream objects),
    so the assertions are deterministic regardless of capture phases.
    """
    logger = logging.getLogger("snow_agent")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    buffer = _LogBuffer(stream)
    yield buffer

    logger.removeHandler(handler)
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


@pytest.fixture
def piped_stdin(monkeypatch: pytest.MonkeyPatch):
    """Replace the terminal stdin with a pipe carrying the stdin marker."""
    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(f"{STDIN_MARKER}\n".encode()),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)
    return fake_stdin


def cli_json(capsys, *args: str) -> tuple[int, dict]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def test_markers_stay_inside_the_output_fields(
    snow_config: Path,
    pyfake_bin: Path,
    log_capture,
    piped_stdin,
    capfd,
) -> None:
    run_cli(["host", "add", "main", "--json", "--ssh", "fake-target"])
    capfd.readouterr()

    code = run_cli(
        [
            "exec",
            "--host",
            "main",
            "--json",
            "--",
            "/bin/sh",
            "-c",
            f"cat; printf {STDOUT_MARKER}; printf {STDERR_MARKER} >&2",
            ARGV_MARKER,
        ]
    )
    captured = capfd.readouterr()
    assert code == 0
    payload = json.loads(captured.out)

    # The business streams are the sanctioned places for the content.
    assert STDIN_MARKER in payload["stdout"]
    assert STDOUT_MARKER in payload["stdout"]
    assert STDERR_MARKER in payload["stderr"]

    # Every other field is free of argv, stdin and business content.
    scrubbed = {k: v for k, v in payload.items() if k not in ("stdout", "stderr")}
    dump = json.dumps(scrubbed)
    for marker in (ARGV_MARKER, STDIN_MARKER, STDOUT_MARKER, STDERR_MARKER):
        assert marker not in dump

    # Diagnostics logs carry no argv, stdin or business output.
    log_lines = log_capture.lines()
    assert log_lines, "expected diagnostic log lines"
    for marker in (ARGV_MARKER, STDIN_MARKER, STDOUT_MARKER, STDERR_MARKER):
        assert marker not in log_capture.text()

    # Positive control: exec events really were logged with allowed fields.
    assert any("exec_start" in line for line in log_lines)
    assert any('"host": "main"' in line for line in log_lines)


def test_failure_logs_carry_only_codes_not_command_content(
    snow_config: Path,
    pyfake_bin: Path,
    log_capture,
    capfd,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_cli(["host", "add", "main", "--json", "--ssh", "fake-target"])
    capfd.readouterr()
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "exit255")

    code = run_cli(["exec", "--host", "main", "--json", "--", "echo", ARGV_MARKER])
    captured = capfd.readouterr()
    assert code == 2
    payload = json.loads(captured.out)
    assert payload["status"] == "unknown"
    assert ARGV_MARKER not in json.dumps(payload)
    assert ARGV_MARKER not in log_capture.text()
    # The structured error stays generic; SSH stderr text is not trusted as
    # evidence about the business command.
    assert payload["error"]["code"] == "transport_failed"
    assert ARGV_MARKER not in payload["error"]["message"]
    assert "echo" not in payload["error"]["message"]


def test_config_file_holds_only_declared_fields_and_no_secrets(
    snow_config: Path,
    pyfake_bin: Path,
    capfd,
) -> None:
    run_cli(["init", "--json"])
    run_cli(["host", "add", "main", "--json", "--ssh", "user@192.168.1.10"])
    run_cli(["command", "add", "meishi", "--json", "--host", "main", "--bin", "meishi"])
    capfd.readouterr()

    raw = (snow_config / "config.json").read_text()
    document = json.loads(raw)
    assert set(document) == {"schema_version", "hosts", "commands"}
    for host in document["hosts"]:
        assert set(host) == {"name", "transport", "ssh_destination"}
    for command in document["commands"]:
        assert set(command) == {"name", "host", "bin", "cwd"}

    lowered = raw.lower()
    for forbidden in (
        "password",
        "token",
        "secret",
        "private key",
        "begin openssh",
        "begin rsa",
        ARGV_MARKER.lower(),
        STDIN_MARKER.lower(),
    ):
        assert forbidden not in lowered


def test_config_and_logs_never_hold_key_material(
    snow_config: Path,
    pyfake_bin: Path,
    log_capture,
    capfd,
    tmp_path: Path,
) -> None:
    key_marker = "SNOW-TEST-PRIVATE-KEY-MATERIAL"
    key_file = tmp_path / "fake-private-key"
    key_file.write_text(f"-----BEGIN OPENSSH PRIVATE KEY-----\n{key_marker}\n")

    # Only the destination alias is registered; key paths never enter config.
    run_cli(["host", "add", "main", "--json", "--ssh", "fake-target"])
    capfd.readouterr()
    raw = (snow_config / "config.json").read_text()
    assert key_marker not in raw
    assert "BEGIN OPENSSH" not in raw
    assert str(key_file) not in raw
    assert key_marker not in log_capture.text()


def test_log_lines_carry_only_whitelisted_fields(
    snow_config: Path,
    pyfake_bin: Path,
    log_capture,
    capfd,
) -> None:
    run_cli(["host", "add", "main", "--json", "--ssh", "fake-target"])
    capfd.readouterr()
    run_cli(["exec", "--host", "main", "--json", "--", "echo", STDOUT_MARKER])
    capfd.readouterr()
    log_lines = log_capture.lines()
    assert log_lines
    for line in log_lines:
        # Each diagnostic line is one structured event with whitelisted keys.
        assert line.startswith("snow_agent INFO ")
        parts = line.split(" ", 3)
        assert len(parts) == 4
        fields = json.loads(parts[3])
        assert set(fields) <= {"host", "transport", "cid", "duration_ms", "error_code"}
        assert STDOUT_MARKER not in line
