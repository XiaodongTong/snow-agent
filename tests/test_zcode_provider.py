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
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(home))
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
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(home))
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


def test_catalog_query_is_read_only_and_never_starts_agent_session(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """delegate models --agent zcode never invokes zcode.cjs or writes task files."""
    from snow_agent.cli.app import run_cli

    argv_dump = tmp_path / "zcode-argv-dump.txt"
    monkeypatch.setenv("SNOW_FAKE_ZCODE_ARGV_DUMP", str(argv_dump))
    env_dump = tmp_path / "zcode-env-dump.txt"
    monkeypatch.setenv("SNOW_FAKE_ZCODE_ENV_DUMP", str(env_dump))
    config_dir = tmp_path / "snow-cfg"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))

    code = run_cli(["delegate", "models", "--agent", "zcode", "--json"])
    assert code == 0
    import json

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    catalog = payload["catalog"]
    assert catalog["agent"] == "zcode"
    assert catalog["source"] == "account-plan"
    assert [g["plan"] for g in catalog["providers"]] == [
        "start-plan",
        "individual-coding-plan",
    ]
    assert [m["model"] for m in catalog["providers"][0]["models"]] == ["GLM-5.3-Flash"]
    assert [m["model"] for m in catalog["providers"][1]["models"]] == [
        "GLM-5.3",
        "GLM-5.3-Flash",
    ]
    assert catalog["default"]["plan"] == "start-plan"
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    assert catalog["default"]["status"] == "confirmed"

    # CLI text mode also renders grouped plans cleanly.
    code = run_cli(["delegate", "models", "--agent", "zcode"])
    assert code == 0
    text_out = capsys.readouterr().out
    assert "Start Plan" in text_out
    assert "Coding Plan (Individual)" in text_out
    assert "GLM-5.3-Flash" in text_out
    assert "GLM-5.3" in text_out

    # Neither node/zcode.cjs nor task artifacts were touched.
    assert not argv_dump.exists()
    assert not env_dump.exists()
    assert not (config_dir / "tasks").exists()


def test_catalog_falls_back_to_known_builtin_catalog_when_desktop_runtime_missing(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When MacOS/ZCode runtime is absent, known builtin catalog is still returned."""
    import json

    from snow_agent.adapters.zcode import catalog

    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    desktop_bin = cjs.resolve().parent.parent.parent / "MacOS" / "ZCode"
    desktop_bin.unlink()

    home = tmp_path / "home"
    state = home / ".zcode" / "v2"
    state.mkdir(parents=True)
    (state / "setting.json").write_text(
        json.dumps(
            {
                "providerFamilyDomain": "zai",
                "providerFamilyConnectionSelections": {
                    "zai": {
                        "kind": "team-coding-plan",
                        "organizationId": "org-1",
                        "projectId": "proj-1",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(home))

    result = catalog()
    assert result["source"] == "builtin-catalog"
    assert result["account"]["family"] == "zai"
    assert result["account"]["status"] == "account_unavailable"
    start_group, coding_group = result["providers"]
    assert start_group["availability"] == "account_unavailable"
    assert start_group["models"] == []
    assert start_group["known_models"] == ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]
    assert coding_group["provider"] == "account:zai-team-coding-plan"
    assert coding_group["label"] == "Coding Plan (Team)"
    assert coding_group["availability"] == "account_unavailable"
    assert [m["model"] for m in coding_group["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert result["default"]["status"] == "unknown"
    assert result["default"]["model"] is None
    assert result["builtin_catalog"]["source"] == "bundled"
    assert "org-1" not in json.dumps(result)
    assert "proj-1" not in json.dumps(result)


def test_python_fallback_reads_effective_catalog_and_keeps_override(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Desktop-runtime fallback uses the same versioned cache contract as the runtime."""
    import hashlib
    import json

    from snow_agent.adapters.zcode import BUILTIN_PROVIDER_ENV, catalog

    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    desktop_bin = cjs.resolve().parent.parent.parent / "MacOS" / "ZCode"
    desktop_bin.unlink()
    home = tmp_path / "home"
    state = home / ".zcode" / "v2"
    state.mkdir(parents=True)
    (state / "setting.json").write_text(
        json.dumps(
            {
                "providerFamilyDomain": "bigmodel",
                "providerFamilyConnectionSelections": {
                    "bigmodel": {"kind": "individual-coding-plan"},
                },
            }
        ),
        encoding="utf-8",
    )
    (state / "provider_config.json").write_text(
        json.dumps(
            {
                "config": {
                    "defaultModelSelection": {
                        "providerId": "account:bigmodel-individual-coding-plan",
                        "modelId": "Catalog-Alt-Model",
                        "options": {"reasoningLevel": "max"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(home))
    monkeypatch.setenv("ZCODE_TEST_CLIENT_CONFIG_PLATFORM", "darwin-test")
    digest = hashlib.sha256(b"https://zcode.z.ai").hexdigest()[:32]
    cache = (
        state / "runtime/provider/darwin-test/3.18.2" / f"endpoint-{digest}" / "zcode-builtin.json"
    )
    decoy = state / "runtime/provider/darwin-test/9.9.9" / f"endpoint-{digest}" / "zcode-builtin.json"

    def release(model_id: str, revision: int) -> dict:
        return {
            "schemaVersion": 1,
            "revision": revision,
            "config": {
                "providerConfigRules": {
                    "providerRules": [
                        {
                            "providerId": "account:bigmodel-individual-coding-plan",
                            "config": {"builtinModelIds": [model_id], "api": {"type": "anthropic-messages"}},
                        }
                    ],
                    "templateRules": [],
                },
                "modelConfigRules": {},
            },
        }

    decoy.parent.mkdir(parents=True)
    decoy.write_text(json.dumps(release("decoy-version-model", 99)), encoding="utf-8")
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(release("Catalog-Alt-Model", 48)), encoding="utf-8")

    result = catalog()
    assert result["builtin_catalog"] == {"source": "effective", "revision": 48}
    assert [m["model"] for m in result["providers"][1]["models"]] == ["Catalog-Alt-Model"]
    assert result["default"]["model"] is None
    assert "decoy-version-model" not in json.dumps(result)

    cache.write_text("{not-json", encoding="utf-8")
    bundled = catalog()
    assert bundled["builtin_catalog"]["source"] == "bundled"
    assert "Catalog-Alt-Model" not in json.dumps(bundled)
    assert [m["model"] for m in bundled["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]

    override = tmp_path / "override.json"
    override.write_text(json.dumps(release("override-alt-model", 2)), encoding="utf-8")
    monkeypatch.setenv(BUILTIN_PROVIDER_ENV, str(override))
    overridden = catalog()
    assert overridden["builtin_catalog"]["source"] == "override"
    assert [m["model"] for m in overridden["providers"][1]["models"]] == ["override-alt-model"]


def test_prepare_model_surfaces_no_usable_plan_error_reason(
    fake_zcode_bin: Path, tmp_path: Path
) -> None:
    """Controlled JSON errors from zcode_runtime.mjs map to recoverable SnowError."""
    from snow_agent.adapters.zcode import _prepare_model
    from snow_agent.core.errors import SnowError

    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    desktop_bin = cjs.resolve().parent.parent.parent / "MacOS" / "ZCode"
    desktop_bin.write_text(
        "#!/bin/sh\n"
        'echo \'{"error_code":"no_usable_plan","message":"Neither Start Plan nor a supported Coding Plan connection is available."}\' >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    desktop_bin.chmod(0o755)
    with pytest.raises(SnowError) as err:
        _prepare_model(str(cjs), tmp_path / "task")
    assert err.value.code == "agent_account_unavailable"
    assert err.value.details.get("reason") == "no_usable_plan"
    assert "Neither Start Plan" in err.value.message
    assert any("delegate models --agent zcode" in step for step in err.value.next_steps)


@pytest.mark.parametrize(
    "text,expected",
    [
        ('Error: 401 {"error":{"code":"1003","message":"Authorization Token已过期，请重新生成/获取"}}', True),
        ("1003 Authorization Token已过期", True),
        ("Error: Authorization Token已过期", True),
        ("API error: Authorization Token expired", True),
        ("Error: code 1003 token expired", True),
        ('Error: 429 {"error":{"code":"2056","message":"quota exceeded"}}', False),
        ('Error: 401 {"error":{"code":"1002","message":"Authorization Token非法"}}', False),
        ("Error: scripted failure", False),
        ("Error: Session not found: sess_123", False),
        ("Processed 1003 files without error", False),
        ("", False),
    ],
)
def test_is_credential_expired_error_classification(text: str, expected: bool) -> None:
    from snow_agent.adapters.zcode import is_credential_expired_error

    assert is_credential_expired_error(text) is expected


def test_continue_latest_uses_continue_flag_without_attach_or_resume(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """continue_latest passes --continue (never --resume or --attach) and records expiry."""
    from snow_agent.adapters.zcode import ZCodeAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec
    from snow_agent.core.errors import SnowError

    task_dir = tmp_path / "task"
    plan = task_dir / "input.md"
    task_dir.mkdir()
    plan.write_text("# plan\n", encoding="utf-8")
    spec = AgentStartSpec(
        cwd=tmp_path, task_dir=task_dir, prompt="continue work", env={}, attach=plan
    )
    # Without zcode-model.json, continue_latest refuses just like resume.
    with pytest.raises(SnowError) as err:
        ZCodeAdapter().continue_latest(spec)
    assert err.value.code == "agent_model_unknown"

    # After a start pins zcode-model.json, continue_latest passes --continue and expiry.
    (task_dir / "zcode-model.json").write_text(
        '{"family":"bigmodel","plan":"individual-coding-plan","model":"GLM-5.3-Flash"}',
        encoding="utf-8",
    )
    captured: list[list[str]] = []
    real_spawn_prepared = ZCodeAdapter._spawn_prepared

    def capture_spawn(self, argv, prepared_spec):
        captured.append(list(argv))
        return real_spawn_prepared(self, argv, prepared_spec)

    monkeypatch.setattr(ZCodeAdapter, "_spawn_prepared", capture_spawn)
    monkeypatch.setenv("SNOW_FAKE_ZCODE_STATIC_EXP", "2027-01-15T08:00:00+00:00")
    monkeypatch.delenv("SNOW_TASK_ID", raising=False)
    proc = ZCodeAdapter().continue_latest(spec)
    try:
        assert proc.credential_expires_at == "2027-01-15T08:00:00+00:00"
        assert len(captured) == 1
        argv = captured[0]
        assert "--continue" in argv
        assert "--resume" not in argv
        assert "--attach" not in argv
    finally:
        proc.wait(timeout=10)


def test_catalog_launch_env_uses_the_prepared_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from snow_agent.adapters.zcode import BUILTIN_PROVIDER_ENV, _catalog_launch_env
    from snow_agent.core.errors import SnowError

    monkeypatch.delenv(BUILTIN_PROVIDER_ENV, raising=False)
    catalog = tmp_path / "effective.json"
    catalog.write_text("{}", encoding="utf-8")
    merged = {**os.environ, **_catalog_launch_env("missing.cjs", {"catalog_path": str(catalog)})}
    assert merged[BUILTIN_PROVIDER_ENV] == str(catalog)

    explicit = tmp_path / "override.json"
    explicit.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(BUILTIN_PROVIDER_ENV, str(explicit))
    kept = {**os.environ, **_catalog_launch_env("missing.cjs", {"catalog_path": str(catalog)})}
    assert kept[BUILTIN_PROVIDER_ENV] == str(explicit)

    missing = tmp_path / "gone.json"
    monkeypatch.delenv(BUILTIN_PROVIDER_ENV, raising=False)
    with pytest.raises(SnowError) as err:
        _catalog_launch_env("missing.cjs", {"catalog_path": str(missing)})
    assert err.value.code == "agent_catalog_unavailable"


def test_native_launch_receives_prepared_catalog_and_model(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from snow_agent.adapters.zcode import ZCodeAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec
    from snow_agent.core.model_selection import ModelSelection

    cjs = Path(os.environ["SNOW_ZCODE_CJS_PATH"])
    desktop = cjs.resolve().parent.parent.parent / "MacOS" / "ZCode"
    catalog = tmp_path / "resolved-catalog.json"
    catalog.write_text('{"revision":48}', encoding="utf-8")
    argv_log = tmp_path / "desktop-argv.txt"
    desktop.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_log)!r}).write_text('\\n'.join(sys.argv), encoding='utf-8')\n"
        "base = Path(sys.argv[3])\n"
        "private = base / 'zcode-runtime-prepared'\n"
        "private.mkdir(parents=True, exist_ok=True)\n"
        "personal = private / 'provider_config.json'\n"
        "personal.write_text('{}', encoding='utf-8')\n"
        "Path(sys.argv[4]).write_text(json.dumps({\n"
        "    'family': 'bigmodel', 'plan': 'individual-coding-plan',\n"
        "    'model': 'GLM-5.4', 'reasoning': 'high',\n"
        "}), encoding='utf-8')\n"
        "print(json.dumps({\n"
        "    'directory': str(private),\n"
        "    'personal': str(personal),\n"
        "    'selection': {'plan': 'individual-coding-plan', 'model': 'GLM-5.4', 'reasoning': 'high'},\n"
        f"    'catalog_path': {str(catalog)!r},\n"
        "    'app_version': sys.argv[5],\n"
        "}))\n",
        encoding="utf-8",
    )
    desktop.chmod(0o755)
    monkeypatch.setenv("SNOW_FAKE_ZCODE_PROVIDER_FILE", str(catalog))
    monkeypatch.delenv("SNOW_TASK_ID", raising=False)
    task_dir = tmp_path / "task"
    spec = AgentStartSpec(
        cwd=tmp_path,
        task_dir=task_dir,
        prompt="ping",
        env={},
        selection=ModelSelection(model="GLM-5.4"),
    )
    proc = ZCodeAdapter().start(spec)
    try:
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.wait(timeout=10)
    logged = argv_log.read_text(encoding="utf-8")
    assert logged.endswith("GLM-5.4") or "\nGLM-5.4" in logged
    assert "GLM-5.4" in logged
