"""Probe-level tests for ``command check``.

Commands execute locally; the pass / fail branches run through the real
execution core on this machine, and commands left over from the removed
SSH world (or pointing at a paired device) report the structured guidance
instead of probing anything.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from snow_agent.core import probes
from snow_agent.core.config import SCHEMA_VERSION, ConfigStore
from snow_agent.core.errors import SnowError
from snow_agent.core.models import ExecutionResult


def register_command(
    config_dir: Path,
    *,
    bin_path: str = "/bin/sh",
    cwd: str | None = None,
    host: str = "local",
    name: str = "probe",
) -> ConfigStore:
    store = ConfigStore(config_dir)
    store.add_command(name, host, bin_path, cwd)
    return store


def _write_legacy_command(store: ConfigStore, host: str) -> None:
    """A command entry referencing a host, as pre-pairing configs carried."""
    hosts: list[dict] = []
    if host == "legacy-ssh":
        hosts.append(
            {"name": host, "transport": "ssh", "ssh_destination": "user@10.0.0.9"}
        )
    elif host == "main":
        hosts.append(
            {
                "name": host,
                "transport": "http",
                "address": "http://10.0.0.9:8801",
                "token": "tok",
            }
        )
    store.ensure_layout()
    store.config_path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "hosts": hosts,
                "commands": [{"name": "probe", "host": host, "bin": "/bin/sh", "cwd": None}],
            }
        )
    )


# ---- command check -----------------------------------------------------------


def test_command_check_resolves_absolute_bin(snow_config: Path) -> None:
    store = register_command(snow_config, bin_path=sys.executable)
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["ok"] is True
    assert Path(report["resolved_path"]) == Path(sys.executable)
    assert report["error"] is None


def test_command_check_resolves_name_via_path(snow_config: Path) -> None:
    store = register_command(snow_config, bin_path="where" if os.name == "nt" else "printf")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["resolved_path"] is not None
    assert report["resolved_path"].lower().endswith("where.exe" if os.name == "nt" else "printf")


def test_command_check_bin_not_resolvable(snow_config: Path) -> None:
    store = register_command(snow_config, bin_path="definitely-not-a-program-xyz")
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "remote_executable_not_found"
    assert report["resolved_path"] is None


def test_command_check_cwd_unavailable(snow_config: Path) -> None:
    store = register_command(snow_config, cwd=str(snow_config / "does-not-exist"))
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "cwd_not_found"
    assert any("--cwd" in step for step in report["next_steps"])


def test_command_check_resolved_path_is_validated(
    snow_config: Path, monkeypatch
) -> None:
    """A polluted first stdout line is not claimed as the resolved path."""

    if os.name == "nt":
        path = snow_config / "with space.cmd"
        path.write_text("@exit /b 1")
        store = register_command(snow_config, bin_path=str(path.with_suffix("")))
        assert Path(probes.check_command("probe", store=store)["resolved_path"]) == path
        return

    def _finished(stdout: str) -> ExecutionResult:
        return ExecutionResult(
            host="local",
            status="completed",
            execution="finished",
            exit_code=0,
            transport_exit_code=None,
            stdout=stdout,
            stderr="",
            output_complete=True,
            duration_ms=1,
        )

    store = register_command(snow_config)
    monkeypatch.setattr(
        probes,
        "execute",
        lambda request, **kwargs: _finished("startup garbage line\n/usr/bin/printf\n"),
    )
    report = probes.check_command("probe", store=store)
    assert report["result"] == "pass"
    assert report["resolved_path"] is None

    monkeypatch.setattr(
        probes, "execute", lambda request, **kwargs: _finished("/usr/bin/printf\n")
    )
    report = probes.check_command("probe", store=store)
    assert report["resolved_path"] == "/usr/bin/printf"


def test_command_check_missing_command(snow_config: Path) -> None:
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("ghost", store=ConfigStore(snow_config))
    assert excinfo.value.code == "command_not_found"


def test_command_check_legacy_ssh_command_guides_repair(snow_config: Path) -> None:
    store = ConfigStore(snow_config)
    _write_legacy_command(store, "legacy-ssh")
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("probe", store=store)
    assert excinfo.value.code == "ssh_transport_removed"
    steps = " ".join(excinfo.value.next_steps)
    assert "daemon start --port" in steps and "host pair" in steps


def test_command_check_paired_host_command_is_local_only(snow_config: Path) -> None:
    store = ConfigStore(snow_config)
    _write_legacy_command(store, "main")
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("probe", store=store)
    assert excinfo.value.code == "remote_exec_unsupported"


def test_command_check_vanished_host_is_reported(snow_config: Path) -> None:
    store = ConfigStore(snow_config)
    _write_legacy_command(store, "ghost-host")
    with pytest.raises(SnowError) as excinfo:
        probes.check_command("probe", store=store)
    assert excinfo.value.code == "remote_exec_unsupported"
    steps = " ".join(excinfo.value.next_steps)
    assert "command add" in steps
