"""Probe-level tests for ``command check``."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from snow_agent.core import probes
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError
from snow_agent.core.models import ExecutionResult


def register_command(
    config_dir: Path,
    *,
    bin_path: str = "/bin/sh",
    cwd: str | None = None,
    name: str = "probe",
) -> ConfigStore:
    store = ConfigStore(config_dir)
    store.add_command(name, bin_path, cwd)
    return store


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
    assert report["error"]["code"] == "executable_not_found"
    assert report["resolved_path"] is None


def test_command_check_cwd_unavailable(snow_config: Path) -> None:
    store = register_command(snow_config, cwd=str(snow_config / "does-not-exist"))
    report = probes.check_command("probe", store=store)
    assert report["result"] == "fail"
    assert report["error"]["code"] == "cwd_not_found"
    assert any("--cwd" in step for step in report["next_steps"])


@pytest.mark.skipif(os.name != "nt", reason="Windows space + PATHEXT resolution")
def test_command_check_windows_space_and_pathext(snow_config: Path) -> None:
    path = snow_config / "with space.cmd"
    path.write_text("@exit /b 1")
    store = register_command(snow_config, bin_path=str(path.with_suffix("")))
    assert Path(probes.check_command("probe", store=store)["resolved_path"]) == path


@pytest.mark.skipif(os.name == "nt", reason="POSIX polluted stdout path validation")
def test_command_check_resolved_path_is_validated(
    snow_config: Path, monkeypatch
) -> None:
    """A polluted first stdout line is not claimed as the resolved path."""

    def _finished(stdout: str) -> ExecutionResult:
        return ExecutionResult(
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
