"""Tests for the built-in agent model configuration loader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from snow_agent.core.agent_models import (
    ModelEntry,
    ModelsConfig,
    describe_models,
    load_models_config,
    read_api_key,
    select_model,
)
from snow_agent.core.errors import SnowError

KEY_NAME = "k.env"

TWO_ENTRY_YAML = """\
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-6-luna
    api_key_file: k.env

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: k.env
"""

DEFAULT_YAML = "default_model: MiniMax-M3.1-flash\n" + TWO_ENTRY_YAML


def _write_yaml(tmp_path: Path, text: str) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_config(tmp_path: Path, text: str = TWO_ENTRY_YAML) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / KEY_NAME).write_text("secret-key-1\n", encoding="utf-8")
    return _write_yaml(tmp_path, text)


def _valid_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": "gpt-6-luna",
        "provider": "openai",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-6-luna",
        "api_key_file": "k.env",
    }
    entry.update(overrides)
    return entry


def _entry_with_key(tmp_path: Path, content: str | None) -> ModelEntry:
    key_path = tmp_path / KEY_NAME
    if content is not None:
        key_path.write_text(content, encoding="utf-8")
    return ModelEntry(
        id="test-model",
        provider="test",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="test-model",
        api_key_path=key_path,
    )


# ---- path resolution -------------------------------------------------------


def test_load_explicit_path(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    config = load_models_config(path)
    assert config.config_path == path
    assert [entry.id for entry in config.entries] == ["gpt-6-luna", "MiniMax-M3.1-flash"]
    first = config.entries[0]
    assert (first.provider, first.protocol, first.base_url, first.model) == (
        "openai",
        "openai",
        "https://api.openai.com/v1",
        "gpt-6-luna",
    )
    assert first.api_key_path == tmp_path / KEY_NAME
    assert config.default_id is None


def test_load_env_dir_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path))
    config = load_models_config()
    assert config.config_path == tmp_path / "models.yaml"


def test_load_default_home_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    _write_config(home / ".snow-agent")
    monkeypatch.delenv("SNOW_AGENT_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    config = load_models_config()
    assert config.config_path == home / ".snow-agent" / "models.yaml"


def test_load_env_dir_wins_over_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")
    config = load_models_config()
    assert config.config_path == tmp_path / "models.yaml"


def test_missing_file_names_expected_path(tmp_path: Path) -> None:
    expected = tmp_path / "models.yaml"
    with pytest.raises(SnowError) as excinfo:
        load_models_config(expected)
    assert excinfo.value.code == "model_config_missing"
    assert str(expected) in excinfo.value.message
    assert excinfo.value.next_steps


def test_missing_default_file_names_expected_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path))
    with pytest.raises(SnowError) as excinfo:
        load_models_config()
    assert excinfo.value.code == "model_config_missing"
    assert str(tmp_path / "models.yaml") in excinfo.value.message


# ---- selection -------------------------------------------------------------


def test_selection_explicit_over_default_over_first(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path, DEFAULT_YAML))
    assert config.default_id == "MiniMax-M3.1-flash"
    assert select_model(config) is config.entries[1]
    assert select_model(config, "gpt-6-luna") is config.entries[0]
    assert select_model(config, "MiniMax-M3.1-flash") is config.entries[1]


def test_selection_first_entry_without_default(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path))
    assert select_model(config) is config.entries[0]


def test_selection_is_case_sensitive(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path))
    assert config.entries[1].model == "MiniMax-M3.1-flash"
    assert select_model(config, "MiniMax-M3.1-flash") is config.entries[1]
    with pytest.raises(SnowError) as excinfo:
        select_model(config, "minimax-m3.1-flash")
    assert excinfo.value.code == "model_not_found"


def test_unknown_model_lists_available_ids(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path))
    with pytest.raises(SnowError) as excinfo:
        select_model(config, "ghost")
    assert excinfo.value.code == "model_not_found"
    assert "gpt-6-luna" in excinfo.value.message
    assert "MiniMax-M3.1-flash" in excinfo.value.message


def test_select_from_empty_config(tmp_path: Path) -> None:
    config = ModelsConfig(entries=(), default_id=None, config_path=tmp_path / "models.yaml")
    with pytest.raises(SnowError) as excinfo:
        select_model(config)
    assert excinfo.value.code == "model_config_empty"


# ---- key file handling ------------------------------------------------------


def test_relative_key_file_resolves_against_yaml_dir(tmp_path: Path) -> None:
    config_dir = tmp_path / "conf"
    config_dir.mkdir()
    (config_dir / KEY_NAME).write_text("secret-key\n", encoding="utf-8")
    path = config_dir / "models.yaml"
    path.write_text(TWO_ENTRY_YAML, encoding="utf-8")
    config = load_models_config(path)
    assert [entry.api_key_path for entry in config.entries] == [config_dir / KEY_NAME] * 2
    assert all(entry.api_key_path.is_absolute() for entry in config.entries)


def test_absolute_key_file_kept_as_is(tmp_path: Path) -> None:
    key_path = tmp_path / "elsewhere.env"
    key_path.write_text("secret\n", encoding="utf-8")
    text = TWO_ENTRY_YAML.replace("api_key_file: k.env", f"api_key_file: {key_path}")
    config = load_models_config(_write_yaml(tmp_path, text))
    assert [entry.api_key_path for entry in config.entries] == [key_path, key_path]


def test_load_does_not_read_key_files(tmp_path: Path) -> None:
    # Listing metadata must work offline without any key file present.
    config = load_models_config(_write_yaml(tmp_path, TWO_ENTRY_YAML))
    assert config.entries[0].api_key_path == tmp_path / KEY_NAME


def test_read_api_key_strips_surrounding_whitespace(tmp_path: Path) -> None:
    entry = _entry_with_key(tmp_path, "  secret-key  \r\n")
    assert read_api_key(entry) == "secret-key"


def test_read_api_key_missing_file(tmp_path: Path) -> None:
    entry = _entry_with_key(tmp_path, None)
    with pytest.raises(SnowError) as excinfo:
        read_api_key(entry)
    assert excinfo.value.code == "model_api_key_invalid"


def test_read_api_key_blank_content(tmp_path: Path) -> None:
    entry = _entry_with_key(tmp_path, "   \n \n")
    with pytest.raises(SnowError) as excinfo:
        read_api_key(entry)
    assert excinfo.value.code == "model_api_key_invalid"


def test_read_api_key_embedded_newline(tmp_path: Path) -> None:
    entry = _entry_with_key(tmp_path, "abc\ndef")
    with pytest.raises(SnowError) as excinfo:
        read_api_key(entry)
    assert excinfo.value.code == "model_api_key_invalid"


# ---- validation on load -----------------------------------------------------


@pytest.mark.parametrize(
    "doc",
    [
        ["not", "a", "mapping"],
        {"provider": "openai"},
        {"models": {"id": "x"}},
        {"models": [42]},
        {"models": [_valid_entry(id=123)]},
        {"models": [_valid_entry(model=None)]},
        {"models": [_valid_entry(provider="")]},
        {"models": [_valid_entry(id="a\tb")]},
        {"models": [_valid_entry(), _valid_entry(provider="other")]},
        {"models": [_valid_entry(protocol="grpc")]},
        {"models": [_valid_entry(base_url="http://api.example.com/v1")]},
        {"models": [_valid_entry(base_url="api.example.com/v1")]},
        {"models": [_valid_entry(base_url="https://")]},
        {"models": [_valid_entry(base_url="https://[::1")]},
        {"default_model": "ghost", "models": [_valid_entry()]},
        {"default_model": 7, "models": [_valid_entry()]},
    ],
    ids=[
        "top-level-list",
        "models-missing",
        "models-not-a-list",
        "entry-not-a-mapping",
        "id-not-a-string",
        "field-null",
        "empty-field",
        "control-char-in-field",
        "duplicate-id",
        "unsupported-protocol",
        "http-base-url",
        "base-url-without-scheme",
        "base-url-without-host",
        "malformed-url",
        "unknown-default-model",
        "default-model-not-a-string",
    ],
)
def test_invalid_documents(tmp_path: Path, doc: object) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_invalid"


def test_empty_models_list(tmp_path: Path) -> None:
    path = _write_yaml(tmp_path, "models: []\n")
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_empty"


def test_invalid_yaml_syntax(tmp_path: Path) -> None:
    path = _write_yaml(tmp_path, "models: [unclosed\n")
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_invalid"


def test_duplicate_id_error_names_the_id(tmp_path: Path) -> None:
    doc = {"models": [_valid_entry(), _valid_entry(provider="other")]}
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_invalid"
    assert "gpt-6-luna" in excinfo.value.message


def test_invalid_entry_error_details(tmp_path: Path) -> None:
    doc = {"models": [_valid_entry(), _valid_entry(id="other-model", protocol="grpc")]}
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_invalid"
    assert str(path) in excinfo.value.message
    assert excinfo.value.details["entry_index"] == 1
    assert excinfo.value.details["entry_id"] == "other-model"
    assert excinfo.value.details["field"] == "protocol"
    assert excinfo.value.next_steps


def test_unknown_default_model_lists_available_ids(tmp_path: Path) -> None:
    doc = {"default_model": "ghost", "models": [_valid_entry()]}
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as excinfo:
        load_models_config(path)
    assert excinfo.value.code == "model_config_invalid"
    assert "gpt-6-luna" in excinfo.value.message


def test_default_model_is_selected_on_load(tmp_path: Path) -> None:
    doc = {"default_model": "solo", "models": [_valid_entry(id="solo")]}
    config = load_models_config(_write_yaml(tmp_path, yaml.safe_dump(doc)))
    assert config.default_id == "solo"
    assert select_model(config) is config.entries[0]


# ---- describe_models --------------------------------------------------------


def test_describe_models_shape_order_and_default_flag(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path, DEFAULT_YAML))
    described = describe_models(config)
    assert described == [
        {
            "id": "gpt-6-luna",
            "provider": "openai",
            "protocol": "openai",
            "model": "gpt-6-luna",
            "default": False,
        },
        {
            "id": "MiniMax-M3.1-flash",
            "provider": "minimax",
            "protocol": "anthropic",
            "model": "MiniMax-M3.1-flash",
            "default": True,
        },
    ]


def test_describe_models_contains_no_key_material(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path))
    described = describe_models(config)
    dumped = json.dumps(described)
    assert "api_key" not in dumped
    assert "k.env" not in dumped
    assert "secret-key-1" not in dumped
    # Without default_model the first entry is the effective default.
    flags = [item["default"] for item in described]
    assert flags[0] is True
    assert not any(flags[1:])
