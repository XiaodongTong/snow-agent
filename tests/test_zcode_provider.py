"""Provider discovery across Desktop and standalone node-bundle layouts."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from snow_agent.adapters.zcode import BUILTIN_PROVIDER_ENV, _provider_env
from snow_agent.core.agent_adapters import probe_target


def test_probe_with_provider_beside_cjs(
    fake_zcode_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Standalone bundles ship provider/ beside the entry point, unlike Desktop.
    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    desktop_provider = Path(os.environ["SNOW_FAKE_ZCODE_PROVIDER_FILE"])
    provider = cjs.parent / "provider" / "zcode-builtin.json"
    provider.parent.mkdir()
    desktop_provider.rename(provider)
    monkeypatch.setenv("SNOW_FAKE_ZCODE_PROVIDER_FILE", str(provider))
    home = cjs.parent / "test-home"
    state = home / ".zcode" / "v2"
    state.mkdir(parents=True)
    (state / "credentials.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    assert probe_target("zcode").available


def test_rounds_run_with_official_app_version_env(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Headless rounds carry the Desktop bundle version for gateway headers."""
    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    home = cjs.parent / "test-home"
    state = home / ".zcode" / "v2"
    state.mkdir(parents=True)
    (state / "credentials.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    env_dump = tmp_path / "env-dump.txt"
    monkeypatch.setenv("SNOW_FAKE_ZCODE_ENV_DUMP", str(env_dump))
    probe = probe_target("zcode")
    assert probe.available, probe.unavailable_reason
    entries = env_dump.read_text(encoding="utf-8").splitlines()
    # One ping round ran, and the gateway version header env came from the
    # installed Desktop bundle (Info.plist CFBundleShortVersionString).
    assert entries == ["ZCODE_APP_VERSION=3.18.2"]


@pytest.mark.parametrize("source", ["parent", "worker"])
def test_explicit_provider_path_is_preserved(
    fake_zcode_bin: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    cjs = os.environ["SNOW_ZCODE_CJS_PATH"]
    explicit = "/custom/provider.json"
    worker_env = {"SNOW_TASK_ID": "t-test"}
    if source == "parent":
        monkeypatch.setenv(BUILTIN_PROVIDER_ENV, explicit)
    else:
        monkeypatch.setenv(BUILTIN_PROVIDER_ENV, "/parent/provider.json")
        worker_env[BUILTIN_PROVIDER_ENV] = explicit
    overrides = _provider_env(cjs, worker_env)
    assert {**os.environ, **overrides}[BUILTIN_PROVIDER_ENV] == explicit
    assert overrides["SNOW_TASK_ID"] == "t-test"
    assert worker_env["SNOW_TASK_ID"] == "t-test"


def test_discovery_resolves_entrypoint_symlink(fake_zcode_bin: Path, tmp_path: Path) -> None:
    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    link = tmp_path / "zcode.cjs"
    link.symlink_to(cjs)
    assert (
        _provider_env(str(link))[BUILTIN_PROVIDER_ENV]
        == os.environ["SNOW_FAKE_ZCODE_PROVIDER_FILE"]
    )
    assert BUILTIN_PROVIDER_ENV not in os.environ


def test_unknown_layout_uses_native_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BUILTIN_PROVIDER_ENV, raising=False)
    assert _provider_env(str(tmp_path / "zcode.cjs")) == {}


def test_round_removes_private_config_but_keeps_model_receipt(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from snow_agent.adapters.zcode import ZCodeAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec

    monkeypatch.delenv("SNOW_TASK_ID", raising=False)
    task_dir = tmp_path / "task"
    spec = AgentStartSpec(cwd=tmp_path, task_dir=task_dir, prompt="ping", env={})
    proc = ZCodeAdapter().start(spec)
    private_dir = Path(proc.runtime_directory)
    assert private_dir.is_dir()
    assert proc.wait(timeout=10) == 0
    assert not private_dir.exists()
    assert (task_dir / "zcode-model.json").is_file()


def test_legacy_resume_does_not_use_personal_default(tmp_path: Path) -> None:
    from snow_agent.adapters.zcode import ZCodeAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec
    from snow_agent.core.errors import SnowError

    spec = AgentStartSpec(cwd=tmp_path, task_dir=tmp_path, prompt="continue", env={})
    with pytest.raises(SnowError) as error:
        ZCodeAdapter().resume("sess-old-without-selection", spec)
    assert error.value.code == "agent_model_unknown"
