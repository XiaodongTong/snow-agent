"""Probe-level tests for ``host test`` and ``command check``.

The pass / unknown / pollution branches run through the shared fake ssh so
the real wrapper protocol is exercised; branch logic that the local system
cannot produce (a missing /bin/sh) is tested with a stubbed execution core.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from snow_agent.core import probes
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError
from snow_agent.core.models import ExecutionResult, result_from_error


def _finished(result_host: str, exit_code: int = 0, stdout: str = "") -> ExecutionResult:
    return ExecutionResult(
        host=result_host,
        status="completed" if exit_code == 0 else "failed",
        execution="finished",
        exit_code=exit_code,
        transport_exit_code=exit_code,
        stdout=stdout,
        stderr="",
        output_complete=True,
        duration_ms=1,
    )


def _prep_exec(result_host: str) -> ExecutionResult:
    return result_from_error(
        result_host,
        SnowError(
            "remote_executable_not_found",
            "prep exec",
            details={"stage": "exec"},
        ),
    )


def register_host(
    config_dir: Path, alias: str = "main", destination: str = "fake-target"
) -> ConfigStore:
    store = ConfigStore(config_dir)
    store.add_host(alias, destination)
    return store


def register_command(
    config_dir: Path,
    *,
    bin_path: str = "/bin/sh",
    cwd: str | None = None,
    host: str = "main",
    name: str = "probe",
) -> ConfigStore:
    store = ConfigStore(config_dir)
    if host != "local":
        store.add_host(host, "fake-target")
    store.add_command(name, host, bin_path, cwd)
    return store


# ---- host test ---------------------------------------------------------------


def test_host_test_all_checks_pass(pyfake_bin: Path, snow_config: Path) -> None:
    report = probes.test_host("main", store=register_host(snow_config))
    assert report["ok"] is True
    assert report["status"] == "pass"
    assert {check["name"]: check["result"] for check in report["checks"]} == {
        "connection": "pass",
        "bin_sh": "pass",
        "basic_execution": "pass",
        "stdout_clean": "pass",
    }
    assert report["error"] is None
    assert report["next_steps"] == []


def test_host_test_connection_unknown(pyfake_bin: Path, snow_config: Path, monkeypatch) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "exit255")
    report = probes.test_host("main", store=register_host(snow_config))
    assert report["status"] == "unknown"
    assert all(check["result"] == "unknown" for check in report["checks"])
    assert report["error"]["code"] == "transport_failed"
    assert any("host test" in step for step in report["next_steps"])


def test_host_test_stdout_pollution(pyfake_bin: Path, snow_config: Path, monkeypatch) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "polluted")
    report = probes.test_host("main", store=register_host(snow_config))
    results = {check["name"]: check["result"] for check in report["checks"]}
    assert results == {
        "connection": "pass",
        "bin_sh": "pass",
        "basic_execution": "pass",
        "stdout_clean": "fail",
    }
    assert report["status"] == "fail"
    assert report["ok"] is False
    assert any("startup" in step for step in report["next_steps"])


def test_host_test_bin_sh_missing(pyfake_bin: Path, snow_config: Path, monkeypatch) -> None:
    """A prep-exec record from the wrapper means /bin/sh is unusable."""
    store = register_host(snow_config)
    monkeypatch.setattr(probes, "execute", lambda request, **kwargs: _prep_exec("main"))
    report = probes.test_host("main", store=store)
    results = {check["name"]: check["result"] for check in report["checks"]}
    # The prep record itself proves the connection and non-interactive auth.
    assert results["connection"] == "pass"
    assert results["bin_sh"] == "fail"
    assert results["basic_execution"] == "fail"
    assert results["stdout_clean"] == "pass"
    assert report["status"] == "fail"
    assert any("/bin/sh" in step for step in report["next_steps"])


def test_host_test_path_lookup_fails_but_sh_works(
    pyfake_bin: Path, snow_config: Path, monkeypatch
) -> None:
    """'true' not on PATH still passes basic execution when /bin/sh works."""

    def fake_execute(request, **kwargs):
        if request.argv == ("true",):
            return _prep_exec("main")
        return _finished("main")

    monkeypatch.setattr(probes, "execute", fake_execute)
    report = probes.test_host("main", store=register_host(snow_config))
    basic = next(check for check in report["checks"] if check["name"] == "basic_execution")
    assert basic["result"] == "pass"
    assert basic["detail"] is not None and "/bin/sh" in basic["detail"]
    assert report["status"] == "pass"


def test_host_test_missing_host(snow_config: Path) -> None:
    with pytest.raises(SnowError) as excinfo:
        probes.test_host("ghost", store=ConfigStore(snow_config))
    assert excinfo.value.code == "host_not_found"


# ---- command check -----------------------------------------------------------


def test_command_check_resolves_absolute_bin(pyfake_bin: Path, snow_config: Path) -> None:
    store = register_command(snow_config, bin_path="/bin/sh")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["ok"] is True
    assert report["resolved_path"] == "/bin/sh"
    assert report["error"] is None


def test_command_check_resolves_name_via_path(pyfake_bin: Path, snow_config: Path) -> None:
    store = register_command(snow_config, bin_path="printf")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["resolved_path"] is not None
    assert report["resolved_path"].endswith("printf")


def test_command_check_bin_not_resolvable(pyfake_bin: Path, snow_config: Path) -> None:
    store = register_command(snow_config, bin_path="definitely-not-a-program-xyz")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "remote_executable_not_found"
    assert report["resolved_path"] is None


def test_command_check_cwd_unavailable(pyfake_bin: Path, snow_config: Path) -> None:
    store = register_command(snow_config, cwd="/definitely/not/on/target")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "remote_cwd_unavailable"
    assert any("--cwd" in step for step in report["next_steps"])


def test_command_check_local_cwd_missing_reports_cwd_step(snow_config: Path) -> None:
    """A local cwd failure must not be misreported as a missing /bin/sh."""
    store = register_command(snow_config, host="local", cwd="/definitely/not/here")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "cwd_not_found"
    assert any("--cwd" in step for step in report["next_steps"])
    assert not any("/bin/sh" in step for step in report["next_steps"])


def test_command_check_transport_unknown(pyfake_bin: Path, snow_config: Path, monkeypatch) -> None:
    monkeypatch.setenv("SNOW_FAKE_SSH_MODE", "exit255")
    report = probes.check_command("probe", store=register_command(snow_config))
    assert report["result"] == "unknown"
    assert report["error"]["code"] == "transport_failed"
    assert any("host test" in step for step in report["next_steps"])


def test_command_check_resolved_path_is_validated(
    snow_config: Path, monkeypatch
) -> None:
    """A polluted first stdout line is not claimed as the resolved path."""

    def fake_execute(request, **kwargs):
        return _finished("main", stdout="startup garbage line\n/usr/bin/printf\n")

    store = register_command(snow_config)
    monkeypatch.setattr(probes, "execute", fake_execute)
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["resolved_path"] is None

    monkeypatch.setattr(
        probes, "execute", lambda request, **kwargs: _finished("main", stdout="/usr/bin/printf\n")
    )
    report = probes.check_command("probe", store=store)
    assert report["resolved_path"] == "/usr/bin/printf"


def test_command_check_missing_command(snow_config: Path) -> None:
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("ghost", store=ConfigStore(snow_config))
    assert excinfo.value.code == "command_not_found"


def test_command_check_missing_host_reference(snow_config: Path) -> None:
    """A command whose host vanished from the config is reported, not guessed."""
    store = register_command(snow_config)
    # Remove the host underneath the command by rewriting the file directly.
    document = {
        "schema_version": 1,
        "hosts": [],
        "commands": [{"name": "probe", "host": "main", "bin": "/bin/sh", "cwd": None}],
    }
    import json

    store.config_path.write_text(json.dumps(document))
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("probe", store=store)
    assert excinfo.value.code == "host_not_found"
