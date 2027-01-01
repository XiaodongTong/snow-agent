"""Baseline tests for the configuration store."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from _platform_checks import assert_private
from snow_agent.core.config import ConfigStore
from snow_agent.core.errors import SnowError


def test_config_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "custom"))
    store = ConfigStore()
    assert store.base_dir == tmp_path / "custom"


def test_is_dev_runtime_distinguishes_source_checkout_from_site_packages(
    tmp_path: Path,
) -> None:
    from snow_agent.core.config import is_dev_runtime

    checkout_file = tmp_path / "repo" / "src" / "snow_agent" / "core" / "config.py"
    checkout_file.parent.mkdir(parents=True)
    checkout_file.write_text("", encoding="utf-8")
    assert is_dev_runtime(checkout_file) is False

    (tmp_path / "repo" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert is_dev_runtime(checkout_file) is True

    installed_file = (
        tmp_path
        / "venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "snow_agent"
        / "core"
        / "config.py"
    )
    installed_file.parent.mkdir(parents=True)
    installed_file.write_text("", encoding="utf-8")
    assert is_dev_runtime(installed_file) is False


@pytest.mark.parametrize(
    ("dev_runtime", "expected_dirname"),
    [
        (True, ".snow-agent-dev"),
        (False, ".snow-agent"),
    ],
)
def test_default_config_dir_isolates_dev_from_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dev_runtime: bool,
    expected_dirname: str,
) -> None:
    from snow_agent.core import config as config_mod
    from snow_agent.core.task_store import TaskStore

    home = tmp_path / "home"
    monkeypatch.delenv("SNOW_AGENT_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(config_mod, "is_dev_runtime", lambda: dev_runtime)

    expected = home / expected_dirname
    assert ConfigStore().base_dir == expected
    assert TaskStore().base_dir == expected



def test_shared_config_migrates_and_preserves_settings(snow_config):
    from snow_agent.core.agent_decisions import DecisionKey, DecisionModel, save_decision_model
    from snow_agent.core.config_inspect import inspect_config
    from snow_agent.core.search_config import load_search_config, save_search_provider
    from snow_agent.core.task_config import task_defaults

    path = snow_config / "config.yaml"
    assert not load_search_config().entries
    assert task_defaults(snow_config, "codex") == ()
    assert not snow_config.exists()
    snow_config.mkdir()
    settings = {
        "task_config": {"codex": [{"model": "demo"}]},
        "web_search": {"providers": [{"id": "exa", "api_key_file": "exa.key"}]},
        "decision_model": {
            "provider": "opencode-go", "protocol": "systemone",
            "model": "jev-1.16", "api_key": "decision-secret",
        },
    }
    for name, section in settings.items():
        filename = "search" if name == "web_search" else name
        (snow_config / f"{filename}.yaml").write_text(yaml.safe_dump(section))
    view = inspect_config()["effective"]
    assert view["decision_model"]["model"] == "jev-1.16"
    assert "decision-secret" not in json.dumps(view)
    assert not path.exists()
    assert load_search_config().entries[0].api_key_path == snow_config / "exa.key"
    assert yaml.safe_load(path.read_text()) == settings
    assert_private(path, 0o600)
    save_search_provider(path, "exa", api_key="replacement")
    save_decision_model(DecisionModel("opencode-go", "jev-1.16", DecisionKey("new-secret")))
    assert load_search_config().entries[0].api_key == "replacement"
    assert task_defaults(snow_config, "codex")[0].model == "demo"
    assert "new-secret" not in json.dumps(inspect_config())


def test_config_merge_keeps_existing_sections_and_unknown_keys(tmp_path):
    from snow_agent.core.search_config import save_search_provider

    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  transport_retry_timeout: 60s\ntask_config: {snow: []}\nextra: true")
    (tmp_path / "task_config.yaml").write_text("snow: [{model: legacy}]")
    save_search_provider(path, "exa", api_key="secret")
    saved = yaml.safe_load(path.read_text())
    assert saved["agent"] == {"transport_retry_timeout": "60s"}
    assert saved["task_config"] == {"snow": []}
    assert saved["extra"] is True
    path.write_text("broken: [")
    with pytest.raises(SnowError):
        save_search_provider(path, "exa", api_key="replacement")
    assert path.read_text() == "broken: ["
