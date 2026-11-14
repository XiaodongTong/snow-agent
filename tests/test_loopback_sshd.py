"""Real OpenSSH loopback integration (proposal §8 安全与参数, 结果协议).

Starts a private ``sshd`` on 127.0.0.1 with freshly generated host and user
keys (no root, no network beyond loopback, nothing touches ``~/.ssh`` or the
system sshd configuration), then drives the real executor against it. This
validates the parameter boundaries, host-key checking and control-record
protocol under a genuine OpenSSH server instead of the fake client.

The whole module is skipped gracefully when the environment does not allow
running sshd (binary missing, sandboxed port binding, ...); every skip says
why. The only concession to the executor's fixed ssh argument vector is the
``-F <client config>`` option injected in front of ``--`` so the tests can
point the client at the private key material — the executor's own options are
unchanged.
"""

from __future__ import annotations

import base64
import getpass
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from snow_agent.core.config import ConfigStore
from snow_agent.core.models import ExecutionRequest
from snow_agent.core.probes import test_host as probe_host
from snow_agent.core.ssh_exec import SshExecutor

SSHD_BIN = "/usr/sbin/sshd"
HOST_ALIAS = "loopback-test"

TRICKY_ARGS = [
    "",
    "with space",
    "single'quote",
    'double"quote',
    "中文参数",
    "line1\nline2",
    "$(touch substituted)",
    "semicolon;pipe|amp",
    "glob*char?[x]",
]


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def loopback_sshd(tmp_path_factory):
    ssh = shutil.which("ssh")
    keygen = shutil.which("ssh-keygen")
    if not (Path(SSHD_BIN).exists() and ssh and keygen):
        pytest.skip("sshd/ssh/ssh-keygen binaries are not available on this machine")

    base = tmp_path_factory.mktemp("loopback-sshd")
    host_key = base / "ssh_host_ed25519_key"
    user_key = base / "user_ed25519_key"
    authorized_keys = base / "authorized_keys"
    config_path = base / "sshd_config"
    log_path = base / "sshd.log"
    pid_path = base / "sshd.pid"

    for key in (host_key, user_key):
        subprocess.run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            check=True,
            capture_output=True,
        )
    authorized_keys.write_bytes(user_key.with_suffix(".pub").read_bytes())
    port = _free_loopback_port()

    config_path.write_text(
        f"Port {port}\n"
        "ListenAddress 127.0.0.1\n"
        f"HostKey {host_key}\n"
        f"AuthorizedKeysFile {authorized_keys}\n"
        f"PidFile {pid_path}\n"
        "StrictModes no\n"
        "UsePAM no\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "PrintMotd no\n"
    )

    proc = subprocess.Popen(
        [SSHD_BIN, "-D", "-e", "-f", str(config_path), "-E", str(log_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ready = False
    for _ in range(50):
        if proc.poll() is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                ready = True
                break
        except OSError:
            time.sleep(0.1)
    if not ready:
        proc.terminate()
        proc.wait(timeout=5)
        log_tail = log_path.read_text()[-400:] if log_path.exists() else ""
        pytest.skip(f"sshd could not start in this environment: {log_tail}")

    # Private client configuration: the alias resolves to our sshd only.
    user = getpass.getuser()
    known_hosts = base / "known_hosts"
    host_pub = host_key.with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"[127.0.0.1]:{port} {host_pub}\n")
    client_config = base / "ssh_client_config"
    client_config.write_text(
        f"Host {HOST_ALIAS}\n"
        "  HostName 127.0.0.1\n"
        f"  Port {port}\n"
        f"  User {user}\n"
        f"  IdentityFile {user_key}\n"
        "  IdentitiesOnly yes\n"
        f"  UserKnownHostsFile {known_hosts}\n"
    )

    probe = subprocess.run(
        [ssh, "-F", str(client_config), "-o", "BatchMode=yes", HOST_ALIAS, "true"],
        capture_output=True,
        timeout=30,
    )
    if probe.returncode != 0:
        proc.terminate()
        proc.wait(timeout=5)
        pytest.skip(
            "loopback ssh authentication unavailable in this environment: "
            f"{probe.stderr.decode('utf-8', 'replace')[-300:]}"
        )

    yield SimpleNamespace(
        base=base, port=port, client_config=client_config, proc=proc
    )

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest.fixture
def real_ssh(loopback_sshd, snow_config: Path, monkeypatch: pytest.MonkeyPatch):
    """Executor requests dial the loopback sshd through the private config."""
    original = SshExecutor._ssh_argv

    def patched(self, remote_command):
        argv = original(self, remote_command)
        separator = argv.index("--")
        return argv[:separator] + ["-F", str(loopback_sshd.client_config)] + argv[separator:]

    monkeypatch.setattr(SshExecutor, "_ssh_argv", patched)

    store = ConfigStore(snow_config)
    store.add_host("real", HOST_ALIAS)
    host = next(h for h in store.load().hosts if h.name == "real")
    return host


def sh(script: str) -> list[str]:
    return ["/bin/sh", "-c", script]


def test_host_test_passes_over_real_openssh(real_ssh) -> None:
    report = probe_host("real")
    assert report["status"] == "pass", report
    assert all(check["result"] == "pass" for check in report["checks"])


def test_argv_metacharacters_survive_real_openssh(
    tmp_path: Path, real_ssh
) -> None:
    import conftest

    marker = tmp_path / "substituted-marker"
    counter = tmp_path / "counter"
    dump = conftest.make_argvdump(tmp_path, counter=counter)
    argv = [str(dump), *TRICKY_ARGS, f"literal $(touch {marker})"]

    result = SshExecutor(real_ssh).execute(
        ExecutionRequest(host="real", argv=tuple(argv), timeout=30)
    )
    assert (result.status, result.execution, result.exit_code) == (
        "completed",
        "finished",
        0,
    ), result
    received = [a.decode("utf-8") for a in conftest.read_arg_dump(tmp_path)]
    assert received == argv[1:]
    assert not marker.exists()
    assert conftest.read_counter(counter) == 1


def test_exit_codes_and_binary_output_over_real_openssh(real_ssh) -> None:
    failed = SshExecutor(real_ssh).execute(
        ExecutionRequest(host="real", argv=sh("exit 7"), timeout=30)
    )
    assert (failed.status, failed.execution, failed.exit_code) == (
        "failed",
        "finished",
        7,
    )
    assert failed.transport_exit_code == 7

    binary = SshExecutor(real_ssh).execute(
        ExecutionRequest(host="real", argv=sh("printf '\\377\\376'"), timeout=30)
    )
    assert binary.exit_code == 0
    assert binary.stdout_encoding == "base64"
    assert base64.b64decode(binary.stdout) == b"\xff\xfe"


def test_total_timeout_over_real_openssh(real_ssh) -> None:
    result = SshExecutor(real_ssh).execute(
        ExecutionRequest(host="real", argv=("sleep", "30"), timeout=1.0)
    )
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "timeout"
    assert result.output_complete is False


def test_cwd_preparation_failure_over_real_openssh(real_ssh) -> None:
    result = SshExecutor(real_ssh).execute(
        ExecutionRequest(
            host="real", argv=("true",), cwd="/definitely/not/on/target", timeout=30
        )
    )
    assert (result.status, result.execution) == ("failed", "not_started")
    assert result.exit_code is None
    assert result.error["code"] == "remote_cwd_unavailable"


def test_untrusted_host_key_is_refused(
    loopback_sshd, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StrictHostKeyChecking=yes must refuse an unknown host key."""
    import conftest

    store = ConfigStore(snow_config)
    store.add_host("real", HOST_ALIAS)
    host = next(h for h in store.load().hosts if h.name == "real")
    original = SshExecutor._ssh_argv

    # Point the client at a fresh known_hosts without the sshd host key.
    empty_known_hosts = loopback_sshd.base / "unknown_hosts"
    empty_known_hosts.write_text("")
    client_config = loopback_sshd.base / "ssh_client_config_untrusted"
    client_config.write_text(
        f"Host {HOST_ALIAS}\n"
        "  HostName 127.0.0.1\n"
        f"  Port {loopback_sshd.port}\n"
        f"  User {getpass.getuser()}\n"
        f"  IdentityFile {loopback_sshd.base / 'user_ed25519_key'}\n"
        "  IdentitiesOnly yes\n"
        f"  UserKnownHostsFile {empty_known_hosts}\n"
    )

    def patched(self, remote_command):
        argv = original(self, remote_command)
        separator = argv.index("--")
        return argv[:separator] + ["-F", str(client_config)] + argv[separator:]

    monkeypatch.setattr(SshExecutor, "_ssh_argv", patched)
    counter = loopback_sshd.base / "counter"
    dump = conftest.make_argvdump(loopback_sshd.base, counter=counter)

    result = SshExecutor(host).execute(
        ExecutionRequest(host="real", argv=(str(dump),), timeout=30)
    )
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "transport_failed"
    # The business command was never started.
    assert conftest.read_counter(counter) == 0
