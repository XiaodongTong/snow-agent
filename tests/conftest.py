"""Shared acceptance-test fixtures.

The fake ``ssh`` here is a small Python program that mimics the OpenSSH
client's contract: options before ``--``, one destination, then one remote
command string that a POSIX shell must parse. It can record the argv it
received and drive precise stream/exit behaviours through the
``SNOW_FAKE_SSH_MODE`` environment variable, so the real executor, wrapper
protocol and control-record parser are exercised end to end without a network.

``argvdump`` is a test double for a "business" program: it writes its argv
byte-exactly to a dump file (delimited by 0x1e/0x1f) and appends one line to a
counter file per run, so tests can prove what the target received and how
often it ran.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

ARG_DUMP_DELIM_START = b"\x1e"
ARG_DUMP_DELIM_END = b"\x1f"
ARG_DUMP_END = b"\x1e\x1fEND"

PYFAKE_SSH = """\
#!{python}
import os, subprocess, sys, time

mode = os.environ.get("SNOW_FAKE_SSH_MODE", "run")
args_file = os.environ.get("SNOW_SSH_ARGS_FILE", "")
args = sys.argv[1:]
if args_file:
    with open(args_file, "a", encoding="utf-8") as fh:
        fh.write(repr(args) + "\\n")

def split_target(argv):
    for i, a in enumerate(argv):
        if a == "--":
            return argv[i + 1], argv[i + 2:]
    return None, []

dest, rest = split_target(args)
cmd = rest[0] if rest else ""

def run_target():
    return subprocess.run(["/bin/sh", "-c", cmd])

if mode == "run":
    if not cmd:
        sys.exit(255)
    sys.exit(run_target().returncode)
elif mode == "polluted":
    # Simulates remote startup scripts printing to stdout before the target.
    sys.stdout.write("startup-noise\\n")
    sys.stdout.flush()
    if not cmd:
        sys.exit(255)
    sys.exit(run_target().returncode)
elif mode == "exit255":
    sys.exit(255)
elif mode == "run255":
    if cmd:
        run_target()
    sys.exit(255)
elif mode == "partial":
    sys.stdout.write("partial-out")
    sys.stdout.flush()
    sys.stderr.write("partial-err")
    sys.stderr.flush()
    sys.exit(255)
elif mode == "record_then_hang":
    if cmd:
        run_target()
    sys.stderr.flush()
    sys.stdout.flush()
    time.sleep(60)
    sys.exit(0)
elif mode == "run_then_hang_silent":
    # Runs the target for real (side effects happen) but swallows stderr, so
    # the executor never sees an exit record; used to prove no replay.
    if cmd:
        subprocess.run(["/bin/sh", "-c", cmd], stderr=subprocess.DEVNULL)
    time.sleep(60)
    sys.exit(0)
elif mode == "splitrec":
    if not cmd:
        sys.exit(255)
    proc = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True)
    data = proc.stderr
    for byte in data:
        sys.stderr.buffer.write(bytes([byte]))
        sys.stderr.buffer.flush()
        time.sleep(0.002)
    sys.stdout.buffer.write(proc.stdout)
    sys.stdout.buffer.flush()
    sys.exit(proc.returncode)
elif mode == "hostkeyfail":
    sys.stderr.write("Host key verification failed.\\r\\n")
    sys.stderr.flush()
    sys.exit(255)
elif mode == "authfail":
    sys.stderr.write("user@host: Permission denied (publickey).\\r\\n")
    sys.stderr.flush()
    sys.exit(255)
elif mode == "hang":
    time.sleep(60)
    sys.exit(0)
else:
    sys.exit(255)
"""

ARGV_DUMP = """\
#!{python}
import os, sys

dump_path = {dump!r}
counter_path = {counter!r}

with open(dump_path, "wb") as fh:
    for arg in sys.argv[1:]:
        fh.write(b"\\x1e")
        fh.write(os.fsencode(arg))
        fh.write(b"\\x1f")
    fh.write(b"\\x1e\\x1fEND")

if counter_path:
    with open(counter_path, "a", encoding="utf-8") as fh:
        fh.write("run\\n")
sys.exit(0)
"""


def install_executable(directory: Path, name: str, text: str) -> Path:
    """Write an executable script into ``directory`` (created on demand)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text)
    path.chmod(
        stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
    )
    return path


def parse_arg_dump(raw: bytes) -> list[bytes]:
    """Split an argvdump payload back into the exact argument bytes."""
    assert raw.endswith(ARG_DUMP_END), raw[-32:]
    body = raw[: -len(ARG_DUMP_END)]
    args = []
    index = 0
    while index < len(body):
        assert body[index : index + 1] == ARG_DUMP_DELIM_START
        end = body.index(ARG_DUMP_DELIM_END, index)
        args.append(body[index + 1 : end])
        index = end + 1
    return args


@pytest.fixture
def snow_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated configuration directory via SNOW_AGENT_CONFIG_DIR."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    return config_dir


@pytest.fixture
def pyfake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the Python fake ssh first on PATH; return its bin directory."""
    bin_dir = tmp_path / "pyfake-bin"
    install_executable(bin_dir, "ssh", PYFAKE_SSH.format(python=sys.executable))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


@pytest.fixture
def args_spy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """File the fake ssh appends one repr(argv) line to per invocation."""
    spy = tmp_path / "ssh-args-spy.txt"
    monkeypatch.setenv("SNOW_SSH_ARGS_FILE", str(spy))
    return spy


def make_argvdump(tmp_path: Path, counter: Path | None = None) -> Path:
    """Create the argv-dumping target program and return its path."""
    return install_executable(
        tmp_path / "targets",
        "argvdump",
        ARGV_DUMP.format(
            python=sys.executable,
            dump=str(tmp_path / "argv-dump.bin"),
            counter=str(counter) if counter else None,
        ),
    )


def read_arg_dump(tmp_path: Path) -> list[bytes]:
    return parse_arg_dump((tmp_path / "argv-dump.bin").read_bytes())


def read_counter(counter: Path) -> int:
    if not counter.exists():
        return 0
    return len([line for line in counter.read_text().splitlines() if line])


def run_ssh_argv_spy(spy: Path) -> list[list[str]]:
    """All recorded fake-ssh argv lists, in invocation order."""
    if not spy.exists():
        return []
    return [
        eval(line, {"__builtins__": {}}, {})  # noqa: S307 - test-controlled file
        for line in spy.read_text().splitlines()
        if line.strip()
    ]
