"""Probe unit tests for the delivered JSONL agent adapters.

Each adapter probe runs the PATH-injected fake binary (``PYFAKE_JSONL_AGENT``
in conftest); a per-product ``probe`` config drives the version gate, the
login probe and the opencode permission policy through every pass/fail
branch without real CLIs.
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
    assert "1.19.5" in _check(result, "version")["detail"]
    assert "3 stored credential(s)" in _check(result, "credentials")["detail"]


def test_opencode_version_outside_baseline_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"version": "1.10.0"})
    result = probe_target("opencode")
    assert result.available is False
    assert "outside the verified baseline" in result.unavailable_reason
    assert _check(result, "version")["result"] == "fail"
    # the probe stops at the failed gate
    assert [check["name"] for check in result.checks] == ["binary", "version"]


def test_opencode_unrecognized_version_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"version": "opencode beta"})
    result = probe_target("opencode")
    assert result.available is False
    assert "unrecognized version output" in result.unavailable_reason


def test_opencode_without_credentials_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"credentials": 0})
    result = probe_target("opencode")
    assert result.available is False
    assert "no stored credentials" in result.unavailable_reason
    assert _check(result, "credentials")["result"] == "fail"
    assert _check(result, "credentials")["detail"] == "0 stored credential(s)"


def test_opencode_ask_permission_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"permission": {"*": "ask"}})
    result = probe_target("opencode")
    assert result.available is False
    assert _check(result, "permission")["result"] == "fail"
    assert "ask" in result.unavailable_reason
    assert "*=ask" in result.unavailable_reason


def test_opencode_missing_permission_config_fails(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, OPENCODE_ENV, {"permission": "absent"})
    result = probe_target("opencode")
    assert result.available is False
    assert _check(result, "permission")["result"] == "fail"
    assert "no permission configuration" in result.unavailable_reason


# ---- claude-code ----------------------------------------------------------------


def test_claude_probe_passes(fake_claude_bin: Path) -> None:
    result = probe_target("claude-code")
    assert result.available is True
    assert result.unavailable_reason is None
    assert [check["name"] for check in result.checks] == ["binary", "version", "login"]
    assert all(check["result"] == "pass" for check in result.checks)
    assert "2.1.204" in _check(result, "version")["detail"]
    assert "oauth_token" in _check(result, "login")["detail"]


def test_claude_version_outside_baseline_fails(
    fake_claude_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, CLAUDE_ENV, {"version": "2.1.100 (Claude Code)"})
    result = probe_target("claude-code")
    assert result.available is False
    assert "outside the verified baseline" in result.unavailable_reason
    assert _check(result, "version")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary", "version"]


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


def test_agy_version_below_minimum_fails(
    fake_agy_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _probe_config(tmp_path, monkeypatch, AGY_ENV, {"version": "1.5.2"})
    result = probe_target("antigravity")
    assert result.available is False
    assert "below the required minimum 1.5.3" in result.unavailable_reason
    assert _check(result, "version")["result"] == "fail"
    assert [check["name"] for check in result.checks] == ["binary", "version"]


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
