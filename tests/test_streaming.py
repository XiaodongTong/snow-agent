"""Acceptance tests for live streaming in text mode (proposal §4).

Text mode must forward cleaned output as it arrives, not buffer it until the
command finishes. The timing test runs the CLI as a real subprocess and reads
its stdout pipe incrementally, so buffering at any layer (including
``sys.stdout.buffer`` under a pipe) makes the test fail; JSON mode keeps
capturing into one result object.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core.config import ConfigStore


class _RecordingStdout:
    """Minimal stdout replacement: records every write to ``buffer``."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self.buffer = self  # the executor writes through sys.stdout.buffer

    def write(self, data) -> int:
        with self._lock:
            self._chunks.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def getvalue(self) -> bytes:
        with self._lock:
            out = b""
            for chunk in self._chunks:
                out += chunk.encode("utf-8") if isinstance(chunk, str) else chunk
            return out


def _register_host(config_dir: Path) -> None:
    ConfigStore(config_dir).add_host("main", "fake-target")


def test_text_mode_streams_first_line_to_a_real_pipe_before_completion(
    tmp_path: Path,
    pyfake_bin: Path,
    snow_config: Path,
) -> None:
    """The CLI subprocess must emit the first line before the target finishes.

    The child's stdout is a pipe, so this exercises every buffering layer the
    in-process tests bypass, including ``sys.stdout.buffer`` flush behaviour.
    """
    _register_host(snow_config)
    sentinel = tmp_path / "go-on"
    script = (
        "printf 'first\\n'; "
        f"while [ ! -f {sentinel} ]; do sleep 0.05; done; "
        "printf 'second\\n'"
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "snow_agent",
            "exec",
            "--host",
            "main",
            "--",
            "/bin/sh",
            "-c",
            script,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    seen = bytearray()

    def wait_for(token: bytes, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            readable, _, _ = select.select([fd], [], [], 0.05)
            if not readable:
                continue
            data = os.read(fd, 65536)
            if not data:
                return token in seen
            seen.extend(data)
            if token in seen:
                return True
        return token in seen

    try:
        assert wait_for(b"first\n", 15.0), "first line never reached the pipe live"
        # The target is still waiting on the sentinel: the line arrived
        # before the command finished, proving real streaming.
        assert proc.poll() is None, "CLI finished before the first line was streamed"

        sentinel.write_text("go")
        rest = wait_for(b"second\n", 15.0)
        assert rest, "second line never reached the pipe"
        assert b"first\n" in seen and b"second\n" in seen
        # Let the CLI exit on its own before the cleanup path runs.
        proc.wait(timeout=15.0)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    assert proc.returncode == 0


def test_text_mode_streams_stderr_to_a_real_pipe_before_completion(
    tmp_path: Path,
    pyfake_bin: Path,
    snow_config: Path,
) -> None:
    """Business stderr must also stream live: the control-record parser must
    release short business lines immediately instead of holding them back."""
    _register_host(snow_config)
    sentinel = tmp_path / "go-on"
    script = (
        "echo e1 >&2; "
        f"while [ ! -f {sentinel} ]; do sleep 0.05; done; "
        "echo e2 >&2"
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "snow_agent",
            "exec",
            "--host",
            "main",
            "--",
            "/bin/sh",
            "-c",
            script,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    fd = proc.stderr.fileno()
    os.set_blocking(fd, False)
    seen = bytearray()

    def wait_for(token: bytes, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            readable, _, _ = select.select([fd], [], [], 0.05)
            if not readable:
                continue
            data = os.read(fd, 65536)
            if not data:
                return token in seen
            seen.extend(data)
            if token in seen:
                return True
        return token in seen

    try:
        assert wait_for(b"e1\n", 15.0), "first stderr line never reached the pipe live"
        assert proc.poll() is None, "CLI finished before the first stderr line was streamed"

        sentinel.write_text("go")
        assert wait_for(b"e2\n", 15.0), "second stderr line never reached the pipe"
        assert b"e1\n" in seen and b"e2\n" in seen
        proc.wait(timeout=15.0)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    assert proc.returncode == 0


def test_json_mode_emits_exactly_one_document(
    tmp_path: Path,
    pyfake_bin: Path,
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_host(snow_config)
    recorder = _RecordingStdout()
    monkeypatch.setattr(sys, "stdout", recorder)

    outcome: dict[str, int] = {}
    finished = threading.Event()

    def runner() -> None:
        outcome["code"] = run_cli(
            ["exec", "--host", "main", "--json", "--", "/bin/sh", "-c", "printf streamed"]
        )
        finished.set()

    worker = threading.Thread(target=runner, daemon=True)
    worker.start()
    worker.join(timeout=15.0)
    assert finished.is_set()

    # JSON mode stdout is exactly one result object; any leaked raw chunk
    # before or after it would make this parse fail.
    payload = json.loads(recorder.getvalue())
    assert payload["stdout"] == "streamed"
    assert payload["status"] == "completed"
    assert outcome["code"] == 0
