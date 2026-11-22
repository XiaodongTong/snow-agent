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
    store.pair_host("main", "http://192.168.1.10:8801", "token-1")
    store.add_command("meishi", "local", "/opt/homebrew/bin/meishi", None)
    data = store.load()
    assert data.schema_version == SCHEMA_VERSION
    assert [(h.name, h.transport, h.address, h.token) for h in data.hosts] == [
        ("main", "http", "http://192.168.1.10:8801", "token-1")
    ]
    assert [(c.name, c.host, c.bin, c.cwd) for c in data.commands] == [
        ("meishi", "local", "/opt/homebrew/bin/meishi", None)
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
    store.pair_host("main", "http://10.0.0.1:9000", "tok")
    second = store.init()
    assert second["created"] is False
    assert [h.name for h in store.load().hosts] == ["main"]


def test_repairing_replaces_the_pairing_with_that_name(store: ConfigStore) -> None:
    store.pair_host("main", "http://192.168.1.10:8801", "token-1")
    store.pair_host("main", "http://192.168.1.10:8802", "token-2")
    hosts = store.load().hosts
    assert len(hosts) == 1
    assert (hosts[0].address, hosts[0].token) == ("http://192.168.1.10:8802", "token-2")


def test_pair_host_output_hides_the_credential(store: ConfigStore) -> None:
    view = store.pair_host("main", "http://192.168.1.10:8801", "secret-token")
    assert view == {
        "name": "main",
        "transport": "http",
        "address": "http://192.168.1.10:8801",
    }
    assert "token" not in json.dumps(store.list_hosts())


def test_duplicate_command_conflict_does_not_overwrite(store: ConfigStore) -> None:
    store.add_command("meishi", "local", "meishi", None)
    with pytest.raises(SnowError) as excinfo:
        store.add_command("meishi", "local", "/other/meishi", None)
    assert excinfo.value.code == "command_already_exists"
    assert store.load().commands[0].bin == "meishi"


def test_remove_host_returns_references(store: ConfigStore) -> None:
    """Legacy commands may still reference a host; removal is guarded."""
    store.pair_host("main", "http://10.0.0.1:9000", "tok")
    document = {
        "schema_version": SCHEMA_VERSION,
        "hosts": [
            {"name": "main", "transport": "http", "address": "http://10.0.0.1:9000",
             "token": "tok"}
        ],
        "commands": [
            {"name": "meishi", "host": "main", "bin": "meishi", "cwd": None},
            {"name": "other", "host": "main", "bin": "other", "cwd": None},
        ],
    }
    store.config_path.write_text(json.dumps(document))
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


def test_commands_are_local_only(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.add_command("meishi", "main", "meishi", None)
    assert excinfo.value.code == "remote_exec_unsupported"
    # The built-in local target needs no registration.
    store.add_command("git", "local", "git", None)
    assert store.load().commands[0].host == "local"


def test_newer_schema_version_is_refused(store: ConfigStore) -> None:
    store.init()
    document = json.loads(store.config_path.read_text())
    document["schema_version"] = SCHEMA_VERSION + 1
    store.config_path.write_text(json.dumps(document))
    with pytest.raises(SnowError) as excinfo:
        store.pair_host("main", "http://10.0.0.1:9000", "tok")
    assert excinfo.value.code == "config_version_too_new"
    with pytest.raises(SnowError) as excinfo:
        store.load()
    assert excinfo.value.code == "config_version_too_new"


def test_schema_one_document_loads_legacy_ssh_records(store: ConfigStore) -> None:
    document = {
        "schema_version": 1,
        "hosts": [
            {"name": "legacy", "transport": "ssh", "ssh_destination": "user@10.0.0.9"}
        ],
        "commands": [
            {"name": "meishi", "host": "legacy", "bin": "meishi", "cwd": None}
        ],
    }
    store.config_path.write_text(json.dumps(document))
    data = store.load()
    assert data.schema_version == 1
    assert [(h.name, h.transport, h.ssh_destination) for h in data.hosts] == [
        ("legacy", "ssh", "user@10.0.0.9")
    ]
    # Reading is lossless until the next write, which then upgrades the file.
    store.pair_host("new", "http://10.0.0.1:9000", "tok")
    raw = json.loads(store.config_path.read_text())
    assert raw["schema_version"] == SCHEMA_VERSION
    assert {h["name"] for h in raw["hosts"]} == {"legacy", "new"}


def test_malformed_http_host_entry_is_corrupt(store: ConfigStore) -> None:
    store.config_path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "hosts": [{"name": "x", "transport": "http", "address": "http://1.2.3.4:1"}],
                "commands": [],
            }
        )
    )
    with pytest.raises(SnowError) as excinfo:
        store.load()
    assert excinfo.value.code == "config_corrupt"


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
        store.pair_host(name, "http://10.0.0.1:9000", "tok")
    assert excinfo.value.code == code


@pytest.mark.parametrize(
    "address",
    ["", "10.0.0.1:9000", "https://10.0.0.1:9000", "http://10.0.0.1"],
)
def test_invalid_pairing_addresses(store: ConfigStore, address: str) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.pair_host("main", address, "tok")
    assert excinfo.value.code == "invalid_pairing_address"


def test_invalid_credential_rejected(store: ConfigStore) -> None:
    with pytest.raises(SnowError) as excinfo:
        store.pair_host("main", "http://10.0.0.1:9000", "")
    assert excinfo.value.code == "invalid_arguments"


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
                store.pair_host(f"h{index}-{step}", "http://10.0.0.1:9000", "tok")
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
    from snow_agent.core.pairing import PairingStore
    from snow_agent.core.task_store import TaskStore

    home = tmp_path / "home"
    monkeypatch.delenv("SNOW_AGENT_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(config_mod, "is_dev_runtime", lambda: dev_runtime)

    expected = home / expected_dirname
    assert ConfigStore().base_dir == expected
    assert TaskStore().base_dir == expected
    assert PairingStore().base_dir == expected
