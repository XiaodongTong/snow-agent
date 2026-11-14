"""Baseline tests for the SSH executor using a fake local ``ssh`` on PATH.

No real network is involved: the fake client strips the option arguments and
runs the remote command string with the local ``sh``, which exercises the
real wrapper script, shell encoding and control-record parsing end to end.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from snow_agent.core.config import ConfigStore, HostConfig
from snow_agent.core.execution import execute
from snow_agent.core.models import ExecutionRequest
from snow_agent.core.ssh_exec import SshExecutor

FAKE_SSH = """\
#!/bin/sh
# Test double for the OpenSSH client: strips options, runs the command string.
while [ "$#" -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    *) shift ;;
  esac
done
dest=$1; shift
case "${FAKE_SSH_MODE:-run}" in
  exit255) exit 255 ;;
  run255) sh -c "$1"; exit 255 ;;
  # Redirect the orphaned sleep's stdio so it does not hold the executor's
  # pipe write-ends open for the full 30s after the timeout kill.
  hang) sleep 30 >/dev/null 2>&1 ;;
  *) sh -c "$1" ;;
esac
exit $?
"""


@pytest.fixture
def fake_ssh_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    script.write_text(FAKE_SSH)
    script.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


@pytest.fixture
def host() -> HostConfig:
    return HostConfig(name="main", transport="ssh", ssh_destination="fake-target")


def run(host: HostConfig, argv, **kwargs):
    request = ExecutionRequest(host=host.name, argv=tuple(argv), **kwargs)
    return SshExecutor(host).execute(request, capture=True)


def test_normal_run(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["/bin/sh", "-c", "printf out; printf err >&2; exit 0"])
    assert (result.status, result.execution, result.exit_code) == ("completed", "finished", 0)
    assert result.stdout == "out"
    # Control records never leak into the caller's stderr.
    assert "__SNOW_CTL__" not in result.stderr
    assert result.output_complete is True
    assert result.transport_exit_code == 0


def test_business_exit_code_and_transport_remain_distinguishable(
    host: HostConfig, fake_ssh_path: Path
) -> None:
    result = run(host, ["/bin/sh", "-c", "exit 4"])
    assert (result.status, result.execution, result.exit_code) == ("failed", "finished", 4)


def test_target_exit_255_with_record_is_finished(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["/bin/sh", "-c", "exit 255"])
    assert (result.status, result.execution, result.exit_code) == ("failed", "finished", 255)
    assert result.transport_exit_code == 255


def test_transport_255_without_record_is_unknown(host: HostConfig, fake_ssh_path: Path) -> None:
    os.environ["FAKE_SSH_MODE"] = "exit255"
    try:
        result = run(host, ["true"])
    finally:
        del os.environ["FAKE_SSH_MODE"]
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.transport_exit_code == 255
    assert result.error["code"] == "transport_failed"
    assert any("host test" in step for step in result.error["next_steps"])


def test_record_then_transport_failure_keeps_target_result(
    host: HostConfig, fake_ssh_path: Path
) -> None:
    os.environ["FAKE_SSH_MODE"] = "run255"
    try:
        result = run(host, ["/bin/sh", "-c", "printf done; exit 6"])
    finally:
        del os.environ["FAKE_SSH_MODE"]
    assert (result.status, result.execution, result.exit_code) == ("failed", "finished", 6)
    assert result.stdout == "done"


def test_cwd_preparation_failure_is_not_started(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["true"], cwd="/definitely/not/on/target")
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.exit_code is None
    assert result.error["code"] == "remote_cwd_unavailable"


def test_missing_executable_preparation_failure(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["definitely-not-a-program-xyz"])
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "remote_executable_not_found"


def test_absolute_path_preparation_failure(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["/no/such/path"])
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "remote_executable_not_found"


def test_stdin_forwarded_and_closed(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["cat"], stdin=b"through-ssh")
    assert result.stdout == "through-ssh"


def test_argv_reaches_target_verbatim(host: HostConfig, fake_ssh_path: Path) -> None:
    # Metacharacters must arrive as literal argv, not be executed by a shell.
    result = run(host, ["printf", "%s\\n", "a;b|c$(&) d", "*"])
    assert result.stdout == "a;b|c$(&) d\n*\n"


def test_timeout_is_unknown(host: HostConfig, fake_ssh_path: Path) -> None:
    os.environ["FAKE_SSH_MODE"] = "hang"
    try:
        result = run(host, ["true"], timeout=0.5)
    finally:
        del os.environ["FAKE_SSH_MODE"]
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "timeout"
    # After killing the local ssh, remaining remote output can no longer arrive.
    assert result.output_complete is False


def test_non_utf8_output_uses_base64_marker(host: HostConfig, fake_ssh_path: Path) -> None:
    import base64

    result = run(host, ["/bin/sh", "-c", 'printf "\\377\\376\\375"'])
    assert result.stdout_encoding == "base64"
    assert base64.b64decode(result.stdout) == b"\xff\xfe\xfd"


def test_output_limit_truncates_but_drains(host: HostConfig, fake_ssh_path: Path) -> None:
    limited = SshExecutor(host, output_limit=64)
    request = ExecutionRequest(
        host=host.name, argv=("/bin/sh", "-c", "printf %s $(yes x | head -c 4096)")
    )
    result = limited.execute(request, capture=True)
    assert result.stdout_truncated is True
    assert len(result.stdout) <= 64
    # Reaching the limit did not stop the drain: the run completed normally.
    assert (result.status, result.execution, result.exit_code) == ("completed", "finished", 0)


def test_dispatch_host_not_found(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    request = ExecutionRequest(host="ghost", argv=("true",))
    result = execute(request, store=store)
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "host_not_found"


def test_dispatch_local_uses_local_executor(tmp_path: Path) -> None:
    request = ExecutionRequest(host="local", argv=("/bin/sh", "-c", "printf ok"))
    result = execute(request, store=ConfigStore(tmp_path))
    assert (result.status, result.stdout) == ("completed", "ok")


def test_relative_cwd_rejected_for_remote(host: HostConfig, fake_ssh_path: Path) -> None:
    result = run(host, ["true"], cwd="relative/path")
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.error["code"] == "invalid_cwd"
