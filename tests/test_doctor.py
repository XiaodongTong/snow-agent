"""``doctor`` diagnostic tree tests.

The paired RPC and model endpoint probes added by --network use
monkeypatched transports to cover pass, auth, timeout and unreachable verdicts.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import doctor
from snow_agent.core.errors import SnowError
from snow_agent.core.job_store import JobStore
from snow_agent.core.task_store import TaskStore
from snow_agent.core.util import process_start_time

pytestmark = pytest.mark.usefixtures("stub_doctor_adapter_probes")


def _status(result: dict, check_id: str) -> dict:
    for category in result["categories"]:
        for check in category["checks"]:
            if check["id"] == check_id:
                return check
    raise AssertionError(f"check {check_id} missing")


def _check_ids(result: dict) -> list[str]:
    return [
        check["id"]
        for category in result["categories"]
        for check in category["checks"]
    ]


def _write_models(snow_config: Path, *, key: bool = True) -> None:
    import yaml

    snow_config.mkdir(parents=True, exist_ok=True)
    key_file = snow_config / "k.env"
    entry: dict = {
        "id": "prov/m-1",
        "provider": "prov",
        "protocol": "openai",
        "base_url": "https://api.example.com/v1",
        "model": "m-1",
        # The parser always requires the reference; only the file itself is
        # optional, so the missing-key-file verdict stays testable.
        "api_key_file": str(key_file),
    }
    if key:
        key_file.write_text("doctor-test-key\n", encoding="utf-8")
    doc = {"models": [entry]}
    models = snow_config / "models.yaml"
    models.write_text(yaml.safe_dump(doc), encoding="utf-8")
    models.chmod(0o600)  # the doctor recommends 0600; wider modes warn


# ---- structure and offline contract -----------------------------------------------


def test_doctor_offline_covers_all_seven_domains(snow_config: Path) -> None:
    result = doctor.run_doctor()
    assert result["mode"] == "offline"
    assert result["schema_version"] == 1
    assert set(result["summary"]) == {"pass", "warn", "fail", "skip"}
    assert [category["id"] for category in result["categories"]] == list(doctor._CATEGORIES)
    assert _check_ids(result)[:1] == ["env.python"]
    for check_id in (
        "env.git", "env.shell", "env.cli_path", "env.config_dir",
        "models.config", "models.credentials", "models.catalog_cache",
        "search.config", "daemon.process", "daemon.task_store",
        "hosts.config", "jobs.store",
        "browser.node", "browser.cli", "browser.chrome", "browser.attach",
    ):
        assert check_id in _check_ids(result), check_id
    # Every warn/fail carries executable next steps.
    for category in result["categories"]:
        for check in category["checks"]:
            if check["status"] in ("warn", "fail"):
                assert check["next_steps"], check_id


def test_doctor_only_filter_and_invalid_value(snow_config: Path) -> None:
    result = doctor.run_doctor(only="env,models")
    assert [category["id"] for category in result["categories"]] == ["env", "models"]
    result = doctor.run_doctor(only="jobs")
    assert [category["id"] for category in result["categories"]] == ["jobs"]
    with pytest.raises(SnowError) as err:
        doctor.run_doctor(only="env,ghost")
    assert err.value.code == "invalid_option_value"
    with pytest.raises(SnowError):
        doctor.run_doctor(only=",")
    # Deduplicated order is preserved.
    result = doctor.run_doctor(only="models,env,models")
    assert [category["id"] for category in result["categories"]] == ["models", "env"]


# ---- models domain -----------------------------------------------------------------


def test_doctor_models_missing_config_warns(snow_config: Path) -> None:
    result = doctor.run_doctor(only="models")
    assert _status(result, "models.config")["status"] == "warn"
    assert _status(result, "models.credentials")["status"] == "skip"
    assert "agent setup" in " ".join(_status(result, "models.config")["next_steps"])


def test_doctor_models_broken_config_fails(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "models.yaml").write_text("{{{", encoding="utf-8")
    result = doctor.run_doctor(only="models")
    assert _status(result, "models.config")["status"] == "fail"
    assert _status(result, "models.credentials")["status"] == "skip"


def test_doctor_models_missing_key_file_fails(snow_config: Path) -> None:
    _write_models(snow_config, key=False)
    result = doctor.run_doctor(only="models")
    check = _status(result, "models.credentials")
    assert check["status"] == "fail"
    assert "prov/m-1" in check["summary"]


def test_doctor_models_ok_and_catalog_cache_warn(snow_config: Path) -> None:
    _write_models(snow_config)
    result = doctor.run_doctor(only="models")
    assert _status(result, "models.config")["status"] == "pass"
    assert _status(result, "models.credentials")["status"] == "pass"
    cache = _status(result, "models.catalog_cache")
    assert cache["status"] == "warn"
    assert any("agent providers" in step for step in cache["next_steps"])


def test_doctor_models_fresh_catalog_cache_passes(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_models(snow_config)
    import time as _time

    monkeypatch.setattr(doctor, "resolve_config_dir", lambda: snow_config)
    cache = snow_config / "provider-catalog.json"
    cache.write_text(
        json.dumps({"fetched_at": _time.time(), "catalog": {}}), encoding="utf-8"
    )
    result = doctor.run_doctor(only="models")
    assert _status(result, "models.catalog_cache")["status"] == "pass"


# ---- search domain ------------------------------------------------------------------


def test_doctor_search_unconfigured_warns(snow_config: Path) -> None:
    result = doctor.run_doctor(only="search")
    check = _status(result, "search.config")
    assert check["status"] == "warn"
    assert any("agent search add" in step for step in check["next_steps"])


def test_doctor_search_unknown_id_warns(snow_config: Path) -> None:
    import yaml

    snow_config.mkdir(parents=True, exist_ok=True)
    key = snow_config / "tavily.key"
    key.write_text("search-key\n", encoding="utf-8")
    (snow_config / "search.yaml").write_text(
        yaml.safe_dump(
            {
                "default_provider": "tavily",
                "providers": [
                    {"id": "tavily", "api_key_file": str(key)},
                    {"id": "ghost-provider", "api_key_file": str(key)},
                ],
            }
        ),
        encoding="utf-8",
    )
    result = doctor.run_doctor(only="search")
    check = _status(result, "search.config")
    assert check["status"] == "warn"
    assert "ghost-provider" in check["summary"]
    assert any("agent search remove ghost-provider" in step for step in check["next_steps"])
    assert _status(result, "search.credentials")["status"] == "pass"


# ---- daemon domain ------------------------------------------------------------------


def test_doctor_daemon_not_running_warns(snow_config: Path) -> None:
    result = doctor.run_doctor(only="daemon")
    check = _status(result, "daemon.process")
    assert check["status"] == "warn"
    assert any("daemon start" in step for step in check["next_steps"])
    assert _status(result, "daemon.task_store")["status"] == "pass"


def test_doctor_daemon_running_with_current_pid_passes(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    started = process_start_time(os.getpid())
    (snow_config / "daemon.pid").write_text(
        json.dumps({"pid": os.getpid(), "started_at": started}) + "\n",
        encoding="utf-8",
    )
    result = doctor.run_doctor(only="daemon")
    assert _status(result, "daemon.process")["status"] == "pass"


def test_doctor_task_store_blocked_tasks_warn(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    store = TaskStore()
    store.init()
    task = store.create_task(
        project_key="/tmp/project",
        agent="codex",
        workflow="coding",
        input_path="/tmp/project/plan.md",
        input_sha256="0" * 64,
        idempotency_key="doctor-test-key",
        fingerprint="fingerprint",
    )
    store.set_blocked(task["task_id"], "agent_processes_alive", None)
    result = doctor.run_doctor(only="daemon")
    check = _status(result, "daemon.task_store")
    assert check["status"] == "warn"
    assert check["details"]["states"].get("blocked") == 1
    assert any("task list" in step for step in check["next_steps"])


# ---- hosts domain -------------------------------------------------------------------


def test_doctor_hosts_legacy_ssh_warns(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "hosts": [
                    {"name": "old", "transport": "ssh", "ssh_destination": "u@h"}
                ],
                "commands": [],
            }
        ),
        encoding="utf-8",
    )
    result = doctor.run_doctor(only="hosts")
    check = _status(result, "hosts.config")
    assert check["status"] == "warn"
    assert "old" in check["summary"]
    assert _status(result, "hosts.connectivity")["status"] == "skip"


def test_doctor_hosts_broken_config_fails(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.json").write_text("garbage", encoding="utf-8")
    result = doctor.run_doctor(only="hosts")
    assert _status(result, "hosts.config")["status"] == "fail"


# ---- adapters domain -----------------------------------------------------------------


def test_doctor_adapters_reports_all_target_names(snow_config: Path) -> None:
    result = doctor.run_doctor(only="adapters")
    ids = [check["id"] for check in result["categories"][0]["checks"]]
    agents = (
        "snow", "codex", "opencode", "claude-code", "antigravity", "zcode",
        "cursor", "grok", "grok-build",
    )
    assert set(ids) == {f"adapters.{agent}" for agent in agents}
    assert _status(result, "adapters.codex")["status"] == "pass"
    for agent in set(agents) - {"codex"}:
        check = _status(result, f"adapters.{agent}")
        assert check["status"] == "warn"
        assert "not installed" in check["summary"]


# ---- jobs domain ---------------------------------------------------------------------


def test_doctor_jobs_without_store_passes(snow_config: Path) -> None:
    result = doctor.run_doctor(only="jobs")
    assert _status(result, "jobs.store")["status"] == "pass"


def test_doctor_jobs_enabled_but_daemon_down_warns(snow_config: Path) -> None:
    snow_config.mkdir(parents=True)
    store = JobStore()
    store.ensure_schema()
    store.add_job(
        name="nightly",
        enabled=True,
        schedule_kind="interval",
        schedule_expr="1h",
        timezone="local",
        collector={"kind": "exec", "argv": ["/bin/true"], "timeout_s": 20},
        filter_spec={"mode": "always"},
        action={"kind": "exec", "argv": ["/bin/true"]},
        overlap_policy="skip",
        next_run_at="2026-01-01T00:00:00+00:00",
    )
    result = doctor.run_doctor(only="jobs")
    check = _status(result, "jobs.store")
    assert check["status"] == "warn"
    assert any("daemon start" in step for step in check["next_steps"])


# ---- network mode -------------------------------------------------------------------


def test_doctor_network_skips_become_probes(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "hosts": [
                    {
                        "name": "main",
                        "transport": "http",
                        "address": "http://192.168.1.10:8801",
                        "token": "doctor-test-token",
                    }
                ],
                "commands": [],
            }
        ),
        encoding="utf-8",
    )
    _write_models(snow_config)
    seen_calls: list[tuple[str, str]] = []
    seen_endpoints: list[tuple[str, str]] = []

    def fake_remote_call(host, op, params, **kwargs):
        seen_calls.append((host, op))
        return {"targets": ["codex", "zcode"]}

    def fake_probe(protocol, base_url, api_key, timeout_s):
        seen_endpoints.append((protocol, base_url))
        assert api_key == "doctor-test-key"
        return 42

    monkeypatch.setattr("snow_agent.core.task_transport.remote_call", fake_remote_call)
    monkeypatch.setattr(doctor, "_probe_endpoint", fake_probe)

    result = doctor.run_doctor(network=True)
    assert result["mode"] == "network"
    host_check = _status(result, "hosts.connectivity.main")
    assert host_check["status"] == "pass"
    assert host_check["details"]["targets"] == 2
    assert seen_calls == [("main", "targets")]
    endpoint = _status(result, "models.endpoint.prov")
    assert endpoint["status"] == "pass"
    assert seen_endpoints == [("openai", "https://api.example.com/v1")]
    # The token never leaks into the result.
    assert "doctor-test-token" not in json.dumps(result)


def test_doctor_network_host_failure_maps_to_fail(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "hosts": [
                    {
                        "name": "main",
                        "transport": "http",
                        "address": "http://192.168.1.10:8801",
                        "token": "doctor-test-token",
                    }
                ],
                "commands": [],
            }
        ),
        encoding="utf-8",
    )

    def fake_remote_call(host, op, params, **kwargs):
        raise SnowError(
            "rpc_auth_rejected",
            "The pairing credential was rejected.",
            next_steps=("Re-run 'snow-agent host pair'.",),
        )

    monkeypatch.setattr("snow_agent.core.task_transport.remote_call", fake_remote_call)
    result = doctor.run_doctor(network=True, only="hosts")
    check = _status(result, "hosts.connectivity.main")
    assert check["status"] == "fail"
    assert any("host pair" in step for step in check["next_steps"])


def test_doctor_network_endpoint_timeout_maps_to_fail(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_models(snow_config)

    def fake_probe(protocol, base_url, api_key, timeout_s):
        raise SnowError("model_request_failed", "did not answer in time")

    monkeypatch.setattr(doctor, "_probe_endpoint", fake_probe)
    result = doctor.run_doctor(network=True, only="models")
    assert _status(result, "models.endpoint.prov")["status"] == "fail"


def test_doctor_network_endpoint_auth_failure_maps_to_fail(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_models(snow_config)

    def fake_probe(protocol, base_url, api_key, timeout_s):
        raise SnowError(
            "model_auth_failed", "The provider rejected the credential.",
            next_steps=("Re-run 'agent setup'.",),
        )

    monkeypatch.setattr(doctor, "_probe_endpoint", fake_probe)
    result = doctor.run_doctor(network=True, only="models")
    check = _status(result, "models.endpoint.prov")
    assert check["status"] == "fail"
    assert "doctor-test-key" not in json.dumps(check)


# ---- CLI surface ---------------------------------------------------------------------


def test_doctor_cli_text_and_strict_exit_code(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    # Fresh config: warnings (missing models/search, daemon down), no fails.
    assert run_cli(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[WARN]" in out and "[PASS]" in out
    assert "summary:" in out and "next:" in out
    assert run_cli(["doctor", "--strict"]) == 1
    capsys.readouterr()


def test_doctor_cli_json_contract(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) >= {
        "schema_version", "ok", "status", "mode", "duration_ms",
        "summary", "categories", "next_steps",
    }
    assert payload["status"] in ("pass", "warn", "fail")


def test_windows_doctor_checks_shell_terminal_and_private_directory(snow_config, monkeypatch):
    import subprocess

    snow_config.mkdir(exist_ok=True)
    monkeypatch.setattr(doctor.pp, "WINDOWS", True)
    monkeypatch.setenv("WT_SESSION", "example")
    monkeypatch.setattr(doctor.pp, "powershell", lambda: "pwsh.exe")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout="7.5.0\n"),
    )
    checks = {item["id"]: item for item in doctor._check_env()}
    assert checks["env.terminal"]["status"] == checks["env.shell"]["status"] == "pass"
    assert checks["env.shell"]["details"]["path"] == "pwsh.exe"
    assert checks["env.config_dir"]["status"] == "pass"
    monkeypatch.setattr(doctor.pp, "powershell", lambda: None)
    checks = {item["id"]: item for item in doctor._check_env()}
    assert checks["env.shell"]["status"] == "fail"
