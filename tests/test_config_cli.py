"""``config path`` / ``config show`` CLI contract tests.

Everything runs against an isolated SNOW_AGENT_CONFIG_DIR. The dominant
guarantee under test is zero side effects: a completely absent config
directory must stay absent after both commands run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli

KEY_MARKER = "sk-super-secret-key-material"


def _json(capsys: pytest.CaptureFixture) -> dict:
    return json.loads(capsys.readouterr().out)


def _write_models_yaml(path: Path, *, key_marker: str) -> Path:
    key_file = path / "k.env"
    key_file.write_text(f"{key_marker}\n", encoding="utf-8")
    doc = {
        "default_model": "prov/m-1",
        "providers": [
            {
                "id": "prov",
                "name": "Prov",
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key_file": str(key_file),
                "headers": {"X-Custom-Token": "bearer-static-secret"},
                "models": [{"id": "m-1", "context_window": 4096}],
            }
        ],
    }
    import yaml

    models = path / "models.yaml"
    models.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return models


# ---- config path ----------------------------------------------------------------


def test_config_path_zero_side_effects_on_empty_dir(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["config", "path", "--json"]) == 0
    payload = _json(capsys)
    assert payload["ok"] is True
    assert payload["config_dir"] == str(snow_config)
    assert payload["config_dir_source"] == "env:SNOW_AGENT_CONFIG_DIR"
    paths = payload["paths"]
    assert set(paths) >= {
        "config_file", "models_file", "rules_file",
        "tasks_db", "jobs_db", "catalog_cache", "daemon_pid", "logs_dir", "tasks_dir",
    }
    assert all(info["exists"] is False for info in paths.values())
    assert paths["config_dir"]["kind"] == "dir"
    assert paths["sessions_dir"]["path"] == str(snow_config / "sessions")
    # The strictly-zero-side-effects contract: nothing was created.
    assert not snow_config.exists()


def test_config_path_text_mode_marks_existing_files(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("{}", encoding="utf-8")
    assert run_cli(["config", "path"]) == 0
    out = capsys.readouterr().out
    assert "config dir:" in out and "config.yaml [exists" in out
    assert "[missing]" in out  # the rest of the store was never created


def test_config_path_reports_dev_runtime_and_env_source(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["config", "path", "--json"]) == 0
    payload = _json(capsys)
    assert payload["dev_runtime"] is True  # tests run from the source checkout
    assert payload["config_dir_source"] == "env:SNOW_AGENT_CONFIG_DIR"


# ---- config show ------------------------------------------------------------------


def test_config_show_full_json_contract(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("task_config: {snow: [{model: local}]}")
    _write_models_yaml(snow_config, key_marker=KEY_MARKER)
    assert run_cli(["config", "show", "--json"]) == 0
    payload = _json(capsys)
    assert payload["schema_version"] == 1 and payload["ok"] is True
    assert payload["section"] == "all"
    assert set(payload["runtime"]) == {
        "version", "dev_runtime", "config_dir", "config_dir_source",
    }
    assert set(payload["env"]) == {
        "SNOW_AGENT_CONFIG_DIR", "SNOW_AGENT_LOG_LEVEL",
        "SNOW_AGENT_CATALOG_URL", "SNOW_DAEMON_TICK_S",
    }
    effective = payload["effective"]
    assert "hosts" not in effective
    assert effective["task_config"]["agents"]["snow"] == [{"model": "local"}]
    models = effective["models"]
    assert models["status"] == "ok"
    assert models["default_model"] == "prov/m-1"
    provider = models["providers"][0]
    assert provider == {
        "id": "prov",
        "name": "Prov",
        "protocol": "openai",
        "base_url": "https://api.example.com/v1",
        "key_source": "file",
        "key_configured": True,
        "model_count": 1,
        "header_names": ["X-Custom-Token"],
    }
    assert effective["web_search"]["status"] == "missing"
    assert effective["jobs"]["status"] == "missing"
    assert effective["daemon"]["running"] is False


def test_config_show_is_fully_redacted(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("task_config: {snow: [{model: local}]}")
    _write_models_yaml(snow_config, key_marker=KEY_MARKER)
    # A URL-shaped env value carries userinfo that must be stripped.
    import os

    os.environ["SNOW_AGENT_CATALOG_URL"] = "https://user:secret-pw@mirror.example.com/api.json"
    try:
        assert run_cli(["config", "show", "--json"]) == 0
        payload = _json(capsys)
    finally:
        del os.environ["SNOW_AGENT_CATALOG_URL"]
    dumped = json.dumps(payload)
    for marker in (KEY_MARKER, "bearer-static-secret", "secret-pw", "user:secret-pw"):
        assert marker not in dumped, marker
    assert payload["env"]["SNOW_AGENT_CATALOG_URL"]["value"].endswith("mirror.example.com/api.json")
    # Header names appear; header values never do.
    assert "X-Custom-Token" in dumped


def test_config_show_sections_pick_single_views(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    assert run_cli(["config", "show", "--section", "models", "--json"]) == 0
    payload = _json(capsys)
    assert payload["section"] == "models"
    assert "env" not in payload
    assert "paths" not in payload
    assert "effective" in payload and set(payload["effective"]) == {"models"}


def test_config_show_rejects_unknown_section(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["config", "show", "--section", "nope", "--json"]) == 1
    assert _json(capsys)["error"]["code"] == "invalid_option_value"


def test_config_show_survives_broken_models_yaml(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("task_config: {snow: [{model: local}]}")
    (snow_config / "models.yaml").write_text("{{{ not yaml", encoding="utf-8")
    assert run_cli(["config", "show", "--json"]) == 0
    payload = _json(capsys)
    effective = payload["effective"]
    assert effective["models"]["status"] == "invalid"
    assert effective["models"]["error"]["code"]
    # Every other section still renders.
    assert effective["task_config"]["status"] == "ok"
    assert effective["daemon"]["running"] is False


def test_config_show_reports_broken_main_yaml(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("bad: [", encoding="utf-8")
    assert run_cli(["config", "show", "--json"]) == 0
    effective = _json(capsys)["effective"]
    assert effective["task_config"]["status"] == "invalid"


def test_config_show_config_overrides_models_path(
    snow_config: Path, capsys: pytest.CaptureFixture, tmp_path: Path
) -> None:
    snow_config.mkdir(parents=True)
    other = _write_models_yaml(tmp_path, key_marker=KEY_MARKER)
    assert run_cli(["config", "show", "--section", "models", "--config",
                    str(other), "--json"]) == 0
    payload = _json(capsys)
    assert payload["effective"]["models"]["config_path"] == str(other)
    assert payload["effective"]["models"]["status"] == "ok"


def test_config_show_daemon_reads_pid_file_without_side_effects(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    import os

    from snow_agent.core.util import process_start_time

    snow_config.mkdir(parents=True)
    started = process_start_time(os.getpid())
    (snow_config / "daemon.pid").write_text(
        json.dumps({"pid": os.getpid(), "started_at": started}) + "\n",
        encoding="utf-8",
    )
    assert run_cli(["config", "show", "--section", "daemon", "--json"]) == 0
    payload = _json(capsys)
    assert payload["effective"]["daemon"]["running"] is True
    assert payload["effective"]["daemon"]["pid"] == os.getpid()


def test_config_show_agent_section_reports_default_configured_and_invalid(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["config", "show", "--section", "agent", "--json"]) == 0
    payload = _json(capsys)
    assert payload["effective"]["agent"]["status"] == "missing"
    assert payload["effective"]["agent"]["transport_retry_timeout_s"] is None
    assert payload["effective"]["agent"]["default_transport_retry_delays_s"] == [2.0, 4.0, 8.0]
    assert not snow_config.exists()

    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: 90s\n", encoding="utf-8"
    )
    assert run_cli(["config", "show", "--section", "agent", "--json"]) == 0
    payload = _json(capsys)
    assert payload["effective"]["agent"]["status"] == "ok"
    assert payload["effective"]["agent"]["transport_retry_timeout_s"] == 90.0

    assert run_cli(["config", "show", "--section", "agent"]) == 0
    text = capsys.readouterr().out
    assert "transport retry timeout: 90s" in text

    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: -1s\ntask_config: {snow: [{model: local}]}\n",
        encoding="utf-8",
    )
    assert run_cli(["config", "show", "--json"]) == 0
    effective = _json(capsys)["effective"]
    assert effective["agent"]["status"] == "invalid"
    assert effective["agent"]["error"]["code"] == "config_invalid"
    assert effective["task_config"]["status"] == "ok"
