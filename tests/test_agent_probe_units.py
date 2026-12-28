"""Probe unit tests for the delivered JSONL agent adapters.

Each adapter probe runs the PATH-injected fake binary (``PYFAKE_JSONL_AGENT``
in conftest); a per-product ``probe`` config drives the version report, the
login probe and the opencode permission policy through every pass/fail branch
without real CLIs. The zcode probe resolves the bundle through
``SNOW_ZCODE_CJS_PATH`` and reads credentials/plan cache from a redirected
``HOME``'s ``~/.zcode/v2`` (read-only), with the ping probe answered by the
same fake.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snow_agent.core.agent_adapters import probe_target

OPENCODE_ENV = "SNOW_FAKE_OPENCODE_CONFIG"
CLAUDE_ENV = "SNOW_FAKE_CLAUDE_CONFIG"
AGY_ENV = "SNOW_FAKE_AGY_CONFIG"


def _probe_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str, probe: dict
) -> None:
    path = tmp_path / "probe-config.json"
    path.write_text(json.dumps({"probe": probe}), encoding="utf-8")
    monkeypatch.setenv(env, str(path))


def _check(result, name: str) -> dict:
    return next(check for check in result.checks if check["name"] == name)


def test_probe_binary_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    for agent in ("opencode", "claude-code", "antigravity"):
        result = probe_target(agent)
        assert result.available is False
        assert "not found on PATH" in (result.unavailable_reason or "")
        assert _check(result, "binary")["result"] == "fail"


# ---- opencode -----------------------------------------------------------------


def test_opencode_probe_passes(fake_opencode_bin: Path) -> None:
    result = probe_target("opencode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == [
        "binary",
        "version",
        "credentials",
        "permission",
    ]
    assert all(check["result"] == "pass" for check in result.checks)
    assert _check(result, "version")["detail"] == "opencode v2.5.1"
    assert _check(result, "credentials")["detail"] == "3 stored credential(s)"


@pytest.mark.parametrize("version", ["1.10.0", "3.0.0-beta.2", "opencode beta"])
def test_opencode_any_version_is_reported_never_gated(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """An upgrade must not need a new baseline: the version is information only."""
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"version": version})
    result = probe_target("opencode")
    assert result.available is True
    assert _check(result, "version") == {"name": "version", "result": "pass", "detail": version}


def test_opencode_version_command_failure_fails(
    fake_opencode_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary that cannot answer ``--version`` is broken, not merely newer."""
    from snow_agent.adapters import opencode

    def failing(argv, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(opencode, "run_probe", failing)
    result = probe_target("opencode")
    assert result.available is False
    assert "opencode --version failed: exec format error" in result.unavailable_reason
    assert [check["name"] for check in result.checks] == ["binary", "version"]


def test_opencode_legacy_cli_probe(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.x prints ``N credentials`` and a config object; both are still read."""
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"cli": "legacy", "credentials": 2})
    result = probe_target("opencode")
    assert result.available is True
    assert _check(result, "version")["detail"] == "1.19.5"
    assert _check(result, "credentials")["detail"] == "2 stored credential(s)"


def test_opencode_without_credentials_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"credentials": 0})
    result = probe_target("opencode")
    assert result.available is False
    assert "no stored credentials" in result.unavailable_reason
    assert _check(result, "credentials")["result"] == "fail"
    assert _check(result, "credentials")["detail"] == "0 stored credential(s)"
    assert [check["name"] for check in result.checks] == ["binary", "version", "credentials"]


def test_opencode_unreadable_credentials_name_the_service(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background service that never answers is not reported as 'no login'."""
    from snow_agent.adapters import opencode

    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"auth_hang": 5})
    monkeypatch.setattr(opencode, "SERVICE_TIMEOUT_S", 0.5)
    result = probe_target("opencode")
    assert result.available is False
    assert "credentials could not be read" in result.unavailable_reason
    assert "opencode service status" in result.unavailable_reason
    assert "no stored credentials" not in result.unavailable_reason
    assert _check(result, "credentials")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary", "version", "credentials"]


def test_opencode_ask_permission_still_available_with_auto(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--auto`` covers ask rules; probe must not mark the target unavailable."""
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"permission": {"*": "ask"}})
    result = probe_target("opencode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert _check(result, "permission")["result"] == "pass"
    assert "--auto" in _check(result, "permission")["detail"]
    # the config sources also list provider credentials: only the rules are read out
    assert "fake-secret-api-key" not in str(result.to_dict())


def test_opencode_missing_permission_config_still_available(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"permission": "absent"})
    result = probe_target("opencode")
    assert result.available is True
    assert _check(result, "permission")["result"] == "pass"
    assert "no permission configuration" in _check(result, "permission")["detail"]
    assert "fake-secret-api-key" not in str(result.to_dict())


# ---- claude-code ----------------------------------------------------------------


def test_claude_probe_passes(fake_claude_bin: Path) -> None:
    result = probe_target("claude-code")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == ["binary", "version", "login"]
    assert all(check["result"] == "pass" for check in result.checks)
    assert "2.1.204" in _check(result, "version")["detail"]
    assert "oauth_token" in _check(result, "login")["detail"]


def test_claude_any_version_is_reported_never_gated(
    fake_claude_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade must not need a new baseline: the version is information only."""
    _probe_config(tmp_path, monkeypatch, CLAUDE_ENV, {"version": "9.9.9 (Claude Code)"})
    result = probe_target("claude-code")
    assert result.available is True
    assert _check(result, "version") == {
        "name": "version",
        "result": "pass",
        "detail": "9.9.9 (Claude Code)",
    }
    assert _check(result, "login")["result"] == "pass"


def test_claude_not_logged_in_fails(
    fake_claude_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, CLAUDE_ENV, {"auth": "none"})
    result = probe_target("claude-code")
    assert result.available is False
    assert "not logged in" in result.unavailable_reason
    assert _check(result, "login")["result"] == "fail"
    assert _check(result, "login")["detail"] == "loggedIn is false"


# ---- antigravity ----------------------------------------------------------------


def test_agy_probe_passes(fake_agy_bin: Path) -> None:
    result = probe_target("antigravity")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == ["binary", "version", "login"]
    assert all(check["result"] == "pass" for check in result.checks)
    assert "1.5.9" in _check(result, "version")["detail"]
    assert _check(result, "login")["detail"] == "cached credentials available"


def test_agy_any_version_is_reported_never_gated(
    fake_agy_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No version floor: an older release is reported and left to the operator."""
    _probe_config(tmp_path, monkeypatch, AGY_ENV, {"version": "1.1.0"})
    result = probe_target("antigravity")
    assert result.available is True
    assert _check(result, "version")["detail"] == "1.1.0"
    assert _check(result, "login")["result"] == "pass"


def test_agy_models_probe_failure_fails(
    fake_agy_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, AGY_ENV, {"auth": "fail"})
    result = probe_target("antigravity")
    assert result.available is False
    assert "no usable cached credentials" in result.unavailable_reason
    assert _check(result, "login")["result"] == "fail"
    assert "no cached credentials" in _check(result, "login")["detail"]


def test_agy_empty_models_list_fails(
    fake_agy_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, AGY_ENV, {"auth": "empty"})
    result = probe_target("antigravity")
    assert result.available is False
    assert _check(result, "login")["result"] == "fail"
    assert "returned no models" in _check(result, "login")["detail"]


# ---- zcode ----------------------------------------------------------------------


ZCODE_ENV = "SNOW_FAKE_ZCODE_CONFIG"


def _zcode_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    credentials: bool = True,
    plan: dict | None = None,
) -> None:
    """Redirect HOME to a fake ~/.zcode/v2 state directory (read-only probe)."""
    home = tmp_path / "zcode-home"
    state = home / ".zcode" / "v2"
    state.mkdir(parents=True)
    if credentials:
        (state / "credentials.json").write_text("{}", encoding="utf-8")
    if plan is not None:
        (state / "coding-plan-cache.json").write_text(
            json.dumps(plan), encoding="utf-8"
        )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(home))


def _available_plan() -> dict:
    return {"entryStatus": {"items": {"builtin:zai-start-plan": {"status": "available"}}}}


def _not_entitled_plan() -> dict:
    return {
        "entryStatus": {
            "items": {
                "builtin:zai-coding-plan": {
                    "status": "unavailable",
                    "reason": "coding_plan_not_entitled",
                }
            }
        }
    }


def test_zcode_probe_passes(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch, plan=_available_plan())
    result = probe_target("zcode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == [
        "binary",
        "runtime",
        "version",
        "login",
        "ping",
    ]
    assert all(check["result"] == "pass" for check in result.checks)
    assert "0.17.1" in _check(result, "version")["detail"]
    assert "credentials file present" in _check(result, "login")["detail"]
    assert "Start Plan preferred" in result.note
    assert "no personal fallback" in result.note


def test_zcode_probe_passes_with_ambient_task_id(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # probe calls executed within a delegated task or dogfood session inherit
    # SNOW_TASK_ID; the probe must still recognize the ping round
    monkeypatch.setenv("SNOW_TASK_ID", "t-ambient-task-id")
    _zcode_home(tmp_path, monkeypatch, plan=_available_plan())
    result = probe_target("zcode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert all(check["result"] == "pass" for check in result.checks)


def test_zcode_bundle_override_missing_fails(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the override wins even when it points at a missing file: a wrong value
    # fails loudly instead of silently falling back to another install
    monkeypatch.setenv("SNOW_ZCODE_CJS_PATH", str(tmp_path / "missing" / "zcode.cjs"))
    result = probe_target("zcode")
    assert result.available is False
    assert "points to a missing file" in (result.unavailable_reason or "")
    assert _check(result, "binary")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary"]


def test_zcode_node_missing_fails(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    result = probe_target("zcode")
    assert result.available is False
    assert _check(result, "runtime")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary", "runtime"]


def test_zcode_018_passes_login_and_ping(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch, plan=_available_plan())
    _probe_config(tmp_path, monkeypatch, ZCODE_ENV, {"version": "0.18.0"})
    result = probe_target("zcode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert _check(result, "version")["result"] == "pass"
    assert "0.18.0" in _check(result, "version")["detail"]
    assert _check(result, "login")["result"] == "pass"
    assert _check(result, "ping")["result"] == "pass"


def test_zcode_any_version_passes_login_and_ping(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade must not need a new baseline: the version is information only."""
    _zcode_home(tmp_path, monkeypatch, plan=_available_plan())
    _probe_config(tmp_path, monkeypatch, ZCODE_ENV, {"version": "0.19.0"})
    result = probe_target("zcode")
    assert result.available is True
    assert result.unavailable_reason is None
    assert _check(result, "version") == {"name": "version", "result": "pass", "detail": "0.19.0"}
    assert _check(result, "login")["result"] == "pass"
    assert _check(result, "ping")["result"] == "pass"


def test_zcode_unreadable_doctor_version_is_reported(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed ``doctor`` layout is not a failed gate; the ping probe decides."""
    _zcode_home(tmp_path, monkeypatch)
    _probe_config(tmp_path, monkeypatch, ZCODE_ENV, {"version": "future"})
    result = probe_target("zcode")
    assert result.available is True
    assert _check(result, "version")["result"] == "pass"
    assert "version: future" in _check(result, "version")["detail"]


def test_zcode_login_missing_fails(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch, credentials=False)
    result = probe_target("zcode")
    assert result.available is False
    assert "not logged in" in result.unavailable_reason
    assert _check(result, "login")["result"] == "fail"
    assert [check["name"] for check in result.checks] == [
        "binary",
        "runtime",
        "version",
        "login",
    ]


def test_zcode_stale_plan_cache_does_not_override_live_account(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch, plan=_not_entitled_plan())
    result = probe_target("zcode")
    assert result.available is True
    assert _check(result, "ping")["result"] == "pass"


def test_zcode_plan_cache_missing_still_passes(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a fresh install has no plan cache yet; the ping probe is the real gate
    _zcode_home(tmp_path, monkeypatch)
    result = probe_target("zcode")
    assert result.available is True
    assert _check(result, "ping")["result"] == "pass"


def test_zcode_ping_failure_fails(
    fake_zcode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _zcode_home(tmp_path, monkeypatch, plan=_available_plan())
    _probe_config(tmp_path, monkeypatch, ZCODE_ENV, {"ping": "fail"})
    result = probe_target("zcode")
    json.dumps(result.to_dict())  # Failure details must survive CLI/RPC serialization.
    assert result.available is False
    assert "credentials expired" in (result.unavailable_reason or "")
    assert _check(result, "ping")["result"] == "fail"
    assert [check["name"] for check in result.checks] == [
        "binary",
        "runtime",
        "version",
        "login",
        "ping",
    ]


# ---- cursor -------------------------------------------------------------------


CURSOR_ENV = "SNOW_FAKE_CURSOR_CONFIG"


def test_cursor_probe_passes(fake_cursor_bin: Path) -> None:
    result = probe_target("cursor")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == ["binary", "version", "login"]
    assert all(check["result"] == "pass" for check in result.checks)
    assert "2026.11.13" in _check(result, "version")["detail"]
    assert "authenticated" in _check(result, "login")["detail"]
    assert result.note is not None
    assert "create-chat" in result.note


def test_cursor_probe_passes_with_api_key(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"auth": "fail"})
    monkeypatch.setenv("CURSOR_API_KEY", "test-key-not-a-secret")
    result = probe_target("cursor")
    assert result.available is True
    assert _check(result, "login")["detail"] == "CURSOR_API_KEY is set"


def test_cursor_older_version_is_reported_never_gated(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No version floor: an older release is reported and left to the operator."""
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"version": "2026.10.01-abc1234"})
    result = probe_target("cursor")
    assert result.available is True
    assert _check(result, "version")["detail"] == "2026.10.01-abc1234"
    assert _check(result, "login")["result"] == "pass"


def test_cursor_unreadable_banner_keeps_the_named_edition(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebranded upgrade is still the product its file name announces."""
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"version": "cursor-beta"})
    result = probe_target("cursor")
    assert result.available is True
    assert _check(result, "version")["detail"] == "cursor-beta"


def test_grok_unreadable_banner_keeps_grok_flags(
    fake_grok_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from snow_agent.adapters import cursor

    monkeypatch.setenv("PATH", str(fake_grok_bin))
    _probe_config(
        tmp_path, monkeypatch, CURSOR_ENV, {"version": "grok-build 3.0", "about": "fail"}
    )
    resolved = cursor._require_binary()
    assert resolved.grok is True
    assert resolved.version == "grok-build 3.0"


def test_cursor_not_logged_in_fails(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"auth": "fail"})
    result = probe_target("cursor")
    assert result.available is False
    assert "not logged in" in (result.unavailable_reason or "")
    assert _check(result, "login")["result"] == "fail"
    assert "Not logged in" in _check(result, "login")["detail"]


def test_cursor_override_missing_fails(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_CURSOR_AGENT_PATH", str(tmp_path / "missing" / "cursor-agent"))
    result = probe_target("cursor")
    assert result.available is False
    assert "points to a missing file" in (result.unavailable_reason or "")
    assert _check(result, "binary")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary"]


def test_cursor_binary_missing_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("SNOW_CURSOR_AGENT_PATH", raising=False)
    result = probe_target("cursor")
    assert result.available is False
    assert "not found on PATH" in (result.unavailable_reason or "")
    assert _check(result, "binary")["result"] == "fail"


def test_grok_only_on_path_probes_identically_through_all_names(
    fake_grok_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from snow_agent.core.agent_adapters import adapter_for, validate_agent_name

    monkeypatch.setenv("PATH", str(fake_grok_bin))
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"auth": "fail", "api_key_notice": True})
    results = []
    for agent in ("cursor", "grok", "grok-build"):
        validate_agent_name(agent)
        assert adapter_for(agent) is adapter_for("cursor")
        result = probe_target(agent)
        assert result.agent == agent and result.available
        assert _check(result, "binary")["detail"] == str(fake_grok_bin / "grok")
        assert _check(result, "version")["detail"] == "grok 2.0.13"
        assert _check(result, "login")["detail"] == "CLI reports using XAI_API_KEY"
        results.append(result.checks)
    assert results[0] == results[1] == results[2]


def test_legacy_cursor_on_path_without_grok(
    fake_cursor_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SNOW_CURSOR_AGENT_PATH")
    monkeypatch.setenv("PATH", str(fake_cursor_bin))
    result = probe_target("grok")
    assert result.available
    assert _check(result, "binary")["detail"] == str(fake_cursor_bin / "cursor-agent")


def test_generic_agent_with_bare_semver_is_rejected(
    fake_grok_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_grok_bin / "grok").rename(fake_grok_bin / "agent")
    monkeypatch.setenv("PATH", str(fake_grok_bin))
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"version": "2.0.13"})
    result = probe_target("grok-build")
    assert not result.available
    assert "Grok Build / Cursor Agent CLI" in result.unavailable_reason


def test_generic_legacy_agent_needs_the_about_fingerprint(
    fake_cursor_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generic = fake_cursor_bin / "agent"
    generic.unlink()
    (fake_cursor_bin / "cursor-agent").rename(generic)
    monkeypatch.delenv("SNOW_CURSOR_AGENT_PATH")
    monkeypatch.setenv("PATH", str(fake_cursor_bin))
    assert probe_target("cursor").available
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"about": "fail"})
    assert not probe_target("cursor").available


@pytest.mark.parametrize("override", ["SNOW_GROK_AGENT_PATH", "SNOW_CURSOR_AGENT_PATH"])
def test_grok_probe_uses_override_and_api_key_without_revealing_value(
    fake_grok_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv(override, str(fake_grok_bin / "grok"))
    _probe_config(tmp_path, monkeypatch, CURSOR_ENV, {"auth": "fail"})
    assert not probe_target("grok").available
    reason = probe_target("grok").unavailable_reason
    assert "grok login" in reason and "XAI_API_KEY" in reason
    monkeypatch.setenv("XAI_API_KEY", "private-test-value")
    result = probe_target("grok")
    assert result.available
    assert _check(result, "login")["detail"] == "XAI_API_KEY is set"
    assert "private-test-value" not in str(result.to_dict())
