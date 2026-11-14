"""Acceptance tests for argv fidelity and destination safety (proposal §8).

OpenSSH concatenates the remote command arguments into one string that the
target shell parses again, so every value must survive that round trip
byte-exactly. These tests capture the remote command string the fake client
received, re-execute it under ``/bin/sh -c`` exactly like the target machine
would, and compare what the target program received with the original argv.

Also covered: option-like SSH destinations are rejected before any client
invocation, and unknown host keys / authentication failures never start the
business command.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import conftest
from snow_agent.cli.app import run_cli
from snow_agent.core.config import ConfigStore
from snow_agent.core.models import ExecutionRequest
from snow_agent.core.ssh_exec import SshExecutor

# Byte-exact tricky payloads: emptiness, whitespace, quotes, unicode, newlines
# and every shell metacharacter that must stay literal.
TRICKY_ARGS = [
    "",
    "with space",
    "single'quote",
    'double"quote',
    "中文参数 with unicode",
    "line1\nline2",
    "dollar$(touch substituted)after",
    "semicolon;pipe|amp&lt;gt>",
    "glob*char?[x]",
    "back\\slash",
    "$HOME ${VAR} `cmd`",
    "-dash-start",
    "'already quoted'",
    "tab\there",
]


@pytest.fixture
def host(snow_config: Path) -> object:
    store = ConfigStore(snow_config)
    store.add_host("main", "fake-target")
    return next(h for h in store.load().hosts if h.name == "main")


def exec_on(host, argv, **kwargs):
    request = ExecutionRequest(host=host.name, argv=tuple(argv), **kwargs)
    return SshExecutor(host).execute(request)


def test_remote_argv_roundtrips_byte_exact_through_real_shell(
    tmp_path: Path, host, pyfake_bin: Path, args_spy: Path
) -> None:
    marker = tmp_path / "substitution-marker"
    counter = tmp_path / "counter"
    dump = conftest.make_argvdump(tmp_path, counter=counter)
    expected = [*TRICKY_ARGS, f"literal $(touch {marker})"]
    argv = [str(dump), *expected]

    result = exec_on(host, argv, timeout=30)

    assert (result.status, result.execution, result.exit_code) == (
        "completed",
        "finished",
        0,
    )
    received = conftest.read_arg_dump(tmp_path)
    assert [a.decode("utf-8") for a in received] == expected
    # No extra execution happened: command substitution stayed literal.
    assert not marker.exists()
    # The target program ran exactly once.
    assert conftest.read_counter(counter) == 1


def test_captured_remote_command_string_executed_by_sh_c_is_safe(
    tmp_path: Path, host, pyfake_bin: Path, args_spy: Path
) -> None:
    """Replay the captured remote command string the way a real target does.

    This is independent of the executor: whatever OpenSSH would hand to the
    remote shell is re-parsed here by /bin/sh, and the wrapper must still
    deliver the original argv via "$@" without any extra evaluation.
    """
    marker = tmp_path / "injection-marker"
    counter = tmp_path / "counter"
    dump = conftest.make_argvdump(tmp_path, counter=counter)
    expected = ["a b", "$(touch injection)", "x;y", "*", "中文\n换行"]
    argv = [str(dump), *expected]
    result = exec_on(host, argv)
    assert result.status == "completed"
    assert conftest.read_counter(counter) == 1

    captured = conftest.run_ssh_argv_spy(args_spy)
    assert captured, "the fake ssh was not invoked"
    remote_command = captured[-1][-1]

    replay = subprocess.run(
        ["/bin/sh", "-c", remote_command], capture_output=True, timeout=30
    )
    # The wrapper's control records may appear on the replay stderr; what
    # matters is the target's view of argv and that it ran exactly once more.
    assert replay.returncode == 0
    received = [a.decode("utf-8") for a in conftest.read_arg_dump(tmp_path)]
    assert received == expected
    assert not marker.exists()
    assert conftest.read_counter(counter) == 2


@pytest.mark.parametrize("inline", [False, True])
def test_option_like_destination_is_rejected_before_dialling(
    tmp_path: Path,
    snow_config: Path,
    pyfake_bin: Path,
    args_spy: Path,
    capsys,
    inline: bool,
) -> None:
    marker = tmp_path / "proxy-marker"
    destination = f"-oProxyCommand=touch {marker}"
    args = ["host", "add", "evil", "--json"]
    if inline:
        args.append(f"--ssh={destination}")
    else:
        args.extend(["--ssh", destination])

    code = run_cli(args)
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_ssh_destination"
    assert not marker.exists()
    # The rejection happened before any ssh process was started.
    assert conftest.run_ssh_argv_spy(args_spy) == []

    store = ConfigStore(snow_config)
    assert [h.name for h in store.load().hosts] == []


def test_destination_reaches_ssh_argv_verbatim_after_separator(
    tmp_path: Path,
    snow_config: Path,
    pyfake_bin: Path,
    args_spy: Path,
    capsys,
) -> None:
    dump = conftest.make_argvdump(tmp_path)
    code = run_cli(["host", "add", "main", "--json", "--ssh", "real-dest-alias"])
    assert code == 0
    capsys.readouterr()
    request = ExecutionRequest(host="main", argv=(str(dump), "payload"))
    store = ConfigStore(snow_config)
    host = next(h for h in store.load().hosts if h.name == "main")
    result = SshExecutor(host).execute(request)
    assert result.status == "completed"

    invocations = conftest.run_ssh_argv_spy(args_spy)
    assert invocations
    for argv in invocations:
        separator = argv.index("--")
        rest = argv[separator + 1 :]
        # First non-option token is the destination itself; the executor's
        # own options live before the separator and must not leak after it.
        assert rest[0] == "real-dest-alias"
        assert not any(token.startswith("-") for token in rest[1:])


@pytest.mark.parametrize("mode", ["hostkeyfail", "authfail"])
def test_host_key_and_auth_failures_never_run_the_business_command(
    tmp_path: Path,
    host,
    pyfake_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    counter = tmp_path / "counter"
    dump = conftest.make_argvdump(tmp_path, counter=counter)
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", mode)

    result = exec_on(host, (str(dump), "must-not-run"))

    # No exit record, no inference: the outcome stays unknown.
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.transport_exit_code == 255
    assert result.error["code"] == "transport_failed"
    assert any("host test" in step for step in result.error["next_steps"])
    # The business command was never started on the target.
    assert conftest.read_counter(counter) == 0
