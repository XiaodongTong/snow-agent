"""Baseline tests for the configuration store."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from snow_agent.core.config import SCHEMA_VERSION, ConfigStore
from snow_agent.core.errors import SnowError


@pytest.fixture
def store(tmp_path: Path) -> ConfigStore:
    return ConfigStore(tmp_path)


def test_atomic_write_and_read_roundtrip(store: ConfigStore) -> None:
    store.add_command("meishi", "/opt/homebrew/bin/meishi", None)
    data = store.load()
    assert data.schema_version == SCHEMA_VERSION
    assert [(c.name, c.bin, c.cwd) for c in data.commands] == [
        ("meishi", "/opt/homebrew/bin/meishi", None)
    ]
    # No temp leftovers; owner-only file in an owner-only directory.
    expected = {"config.json", "config.lock"}
    leftovers = [p for p in store.base_dir.iterdir() if p.name not in expected]
    assert leftovers == []
    assert oct(os.stat(store.config_path).st_mode & 0o777) == "0o600"
    assert oct(os.stat(store.base_dir).st_mode & 0o777) == "0o700"


def test_init_creates_once_and_never_overwrites(store: ConfigStore) -> None:
    first = store.init()
    assert first["created"] is True
    store.add_command("git", "git", None)
    second = store.init()
    assert second["created"] is False
    assert [c.name for c in store.load().commands] == ["git"]


def test_duplicate_command_conflict_does_not_overwrite(store: ConfigStore) -> None:
    store.add_command("meishi", "meishi", None)
    with pytest.raises(SnowError) as excinfo:
        store.add_command("meishi", "/other/meishi", None)
    assert excinfo.value.code == "command_already_exists"
    assert store.load().commands[0].bin == "meishi"


def test_remove_command_and_missing_command(store: ConfigStore) -> None:
    store.add_command("meishi", "meishi", None)
    assert store.remove_command("meishi") == {"removed": "meishi"}
    assert store.load().commands == []
    with pytest.raises(SnowError) as excinfo:
        store.remove_command("ghost")
    assert excinfo.value.code == "command_not_found"


def test_newer_schema_version_is_refused(store: ConfigStore) -> None:
    store.init()
    document = json.loads(store.config_path.read_text())
    document["schema_version"] = SCHEMA_VERSION + 1
    store.config_path.write_text(json.dumps(document))
    with pytest.raises(SnowError) as excinfo:
        store.add_command("git", "git", None)
    assert excinfo.value.code == "config_version_too_new"
    with pytest.raises(SnowError) as excinfo:
        store.load()
    assert excinfo.value.code == "config_version_too_new"


def test_legacy_config_document_ignores_extra_fields(store: ConfigStore) -> None:
    document = {
        "schema_version": 1,
        "commands": [
            {"name": "meishi", "bin": "meishi", "cwd": None}
        ],
    }
    store.config_path.write_text(json.dumps(document))
    data = store.load()
    assert data.schema_version == 1
    assert [(c.name, c.bin, c.cwd) for c in data.commands] == [
        ("meishi", "meishi", None)
    ]
    store.add_command("git", "git", None)
    raw = json.loads(store.config_path.read_text())
    assert raw["schema_version"] == SCHEMA_VERSION
    assert {c["name"] for c in raw["commands"]} == {"meishi", "git"}


def test_invalid_command_fields(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_command("bad name", "git", None)
    assert excinfo.value.code == "invalid_command_name"
    with pytest.raises(SnowError) as excinfo:
        store.add_command("ok", "-rf", None)
    assert excinfo.value.code == "invalid_bin"
    with pytest.raises(SnowError) as excinfo:
        store.add_command("ok", "git", "relative/path")
    assert excinfo.value.code == "invalid_cwd"


def test_concurrent_mutations_do_not_lose_updates(store: ConfigStore) -> None:
    errors: list[Exception] = []

    def worker(index: int) -> None:
        try:
            for step in range(10):
                store.add_command(f"c{index}-{step}", "git", None)
        except Exception as err:  # noqa: BLE001 - collect for assertion
            errors.append(err)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(store.load().commands) == 20


def test_corrupt_json_is_reported(store: ConfigStore) -> None:
    store.init()
    store.config_path.write_text("{not json")
    with pytest.raises(SnowError) as excinfo:
        store.load()
    assert excinfo.value.code == "config_corrupt"


def test_config_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "custom"))
    store = ConfigStore()
    assert store.base_dir == tmp_path / "custom"
    store.init()
    assert (tmp_path / "custom" / "config.json").exists()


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
