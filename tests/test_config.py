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
    store.add_host("main", "user@192.168.1.10")
    store.add_command("meishi", "main", "/opt/homebrew/bin/meishi", None)
    data = store.load()
    assert data.schema_version == SCHEMA_VERSION
    assert [(h.name, h.transport, h.ssh_destination) for h in data.hosts] == [
        ("main", "ssh", "user@192.168.1.10")
    ]
    assert [(c.name, c.host, c.bin, c.cwd) for c in data.commands] == [
        ("meishi", "main", "/opt/homebrew/bin/meishi", None)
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
    store.add_host("main", "user@10.0.0.1")
    second = store.init()
    assert second["created"] is False
    assert [h.name for h in store.load().hosts] == ["main"]


def test_duplicate_host_conflict_does_not_overwrite(store: ConfigStore) -> None:
    store.add_host("main", "user@192.168.1.10")
    with pytest.raises(SnowError) as excinfo:
        store.add_host("main", "user@10.9.9.9")
    assert excinfo.value.code == "host_already_exists"
    assert store.load().hosts[0].ssh_destination == "user@192.168.1.10"


def test_duplicate_command_conflict_does_not_overwrite(store: ConfigStore) -> None:
    store.add_command("meishi", "local", "meishi", None)
    with pytest.raises(SnowError) as excinfo:
        store.add_command("meishi", "local", "/other/meishi", None)
    assert excinfo.value.code == "command_already_exists"
    assert store.load().commands[0].bin == "meishi"


def test_remove_host_returns_references(store: ConfigStore) -> None:
    store.add_host("main", "user@10.0.0.1")
    store.add_command("meishi", "main", "meishi", None)
    store.add_command("other", "main", "other", None)
    with pytest.raises(SnowError) as excinfo:
        store.remove_host("main")
    assert excinfo.value.code == "host_in_use"
    assert sorted(excinfo.value.details["referenced_by"]) == ["meishi", "other"]
    # Unreferenced removal works.
    store.remove_command("meishi")
    store.remove_command("other")
    store.remove_host("main")
    assert [h.name for h in store.load().hosts] == []


def test_remove_missing_host_and_command(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.remove_host("ghost")
    assert excinfo.value.code == "host_not_found"
    with pytest.raises(SnowError) as excinfo:
        store.remove_command("ghost")
    assert excinfo.value.code == "command_not_found"


def test_command_requires_existing_host(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_command("meishi", "main", "meishi", None)
    assert excinfo.value.code == "host_not_found"
    # The built-in local target needs no registration.
    store.add_command("git", "local", "git", None)
    assert store.load().commands[0].host == "local"


def test_newer_schema_version_is_refused(store: ConfigStore) -> None:
    store.init()
    document = json.loads(store.config_path.read_text())
    document["schema_version"] = SCHEMA_VERSION + 1
    store.config_path.write_text(json.dumps(document))
    with pytest.raises(SnowError) as excinfo:
        store.add_host("main", "user@10.0.0.1")
    assert excinfo.value.code == "config_version_too_new"
    with pytest.raises(SnowError) as excinfo:
        store.load()
    assert excinfo.value.code == "config_version_too_new"


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("", "invalid_host_name"),
        ("a b", "invalid_host_name"),
        ("a\nb", "invalid_host_name"),
        ("-flag", "invalid_host_name"),
        ("lo\x07cal", "invalid_host_name"),
        ("x" * 65, "invalid_host_name"),
        ("local", "reserved_host_name"),
    ],
)
def test_invalid_host_names(store: ConfigStore, name: str, code: str) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_host(name, "user@10.0.0.1")
    assert excinfo.value.code == code


@pytest.mark.parametrize(
    "destination",
    ["", "-oProxyCommand=evil", "user@host extra", "user\n@host", "dest\x07"],
)
def test_invalid_ssh_destinations(store: ConfigStore, destination: str) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_host("main", destination)
    assert excinfo.value.code == "invalid_ssh_destination"


def test_invalid_command_fields(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_command("bad name", "local", "git", None)
    assert excinfo.value.code == "invalid_command_name"
    with pytest.raises(SnowError) as excinfo:
        store.add_command("ok", "local", "-rf", None)
    assert excinfo.value.code == "invalid_bin"
    with pytest.raises(SnowError) as excinfo:
        store.add_command("ok", "local", "git", "relative/path")
    assert excinfo.value.code == "invalid_cwd"


def test_concurrent_mutations_do_not_lose_updates(store: ConfigStore) -> None:
    errors: list[Exception] = []

    def worker(index: int) -> None:
        try:
            for step in range(10):
                store.add_host(f"h{index}-{step}", "user@10.0.0.1")
        except Exception as err:  # noqa: BLE001 - collect for assertion
            errors.append(err)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(store.load().hosts) == 20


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
