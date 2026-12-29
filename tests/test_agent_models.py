"""Tests for the built-in agent model configuration loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from _platform_checks import assert_private
from snow_agent.core.agent_models import (
    ModelEntry,
    ModelsConfig,
    ThinkingChoice,
    default_thinking,
    describe_models,
    group_by_provider,
    load_models_config,
    read_api_key,
    save_provider,
    select_model,
    thinking_choices,
)
from snow_agent.core.agent_sessions import open_or_resume_session, remember_model_selection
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


@pytest.mark.parametrize(
    ("dev_runtime", "expected_dirname"),
    [
        (False, ".snow-agent"),
        (True, ".snow-agent-dev"),
    ],
)
def test_load_default_home_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dev_runtime: bool,
    expected_dirname: str,
) -> None:
    from snow_agent.core import config as config_mod

    home = tmp_path / "home"
    _write_config(home / expected_dirname)
    monkeypatch.delenv("SNOW_AGENT_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(config_mod, "is_dev_runtime", lambda: dev_runtime)
    config = load_models_config()
    assert config.config_path == home / expected_dirname / "models.yaml"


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
            "provider_name": "openai",
            "protocol": "openai",
            "model": "gpt-6-luna",
            "reasoning": False,
            "reasoning_levels": [],
            "default_reasoning": None,
            "context_window": None,
            "default": False,
        },
        {
            "id": "MiniMax-M3.1-flash",
            "provider": "minimax",
            "provider_name": "minimax",
            "protocol": "anthropic",
            "model": "MiniMax-M3.1-flash",
            "reasoning": False,
            "reasoning_levels": [],
            "default_reasoning": None,
            "context_window": None,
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


# ---- providers section (v2) -------------------------------------------------------

PROVIDER_YAML = """\
default_model: zhipu/glm-4.7
providers:
  - id: zhipu
    name: Zhipu GLM
    protocol: openai
    base_url: https://open.bigmodel.cn/api/paas/v4
    api_key: inline-secret-1
    models:
      - id: glm-4.7
        name: GLM-4.7
        reasoning: true
        reasoning_options:
          - type: effort
            values: [low, high]
      - id: glm-4.6
"""

MIXED_YAML = TWO_ENTRY_YAML + """\
providers:
  - id: my-vllm
    protocol: openai
    base_url: http://127.0.0.1:8000/v1
    api_key_file: k.env
    models:
      - id: qwen3-max
"""


def test_providers_section_parses_namespaced_entries(tmp_path: Path) -> None:
    config = load_models_config(_write_yaml(tmp_path, PROVIDER_YAML))
    assert [entry.id for entry in config.entries] == ["zhipu/glm-4.7", "zhipu/glm-4.6"]
    first = config.entries[0]
    assert first.provider == "zhipu"
    assert first.provider_name == "Zhipu GLM"
    assert first.display_provider == "Zhipu GLM"
    assert first.protocol == "openai"
    assert first.base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert first.model == "glm-4.7"
    assert first.reasoning is True
    assert first.reasoning_options == ({"type": "effort", "values": ["low", "high"]},)
    assert first.api_key == "inline-secret-1"
    # Inline keys point the sensitive path at the document itself.
    assert first.api_key_path == config.config_path
    second = config.entries[1]
    assert second.reasoning is False
    assert second.reasoning_options == ()
    assert second.provider_name == "Zhipu GLM"
    assert select_model(config).id == "zhipu/glm-4.7"


def test_models_and_providers_coexist(tmp_path: Path) -> None:
    config = load_models_config(_write_config(tmp_path, MIXED_YAML))
    assert [entry.id for entry in config.entries] == [
        "gpt-6-luna",
        "MiniMax-M3.1-flash",
        "my-vllm/qwen3-max",
    ]
    vllm = config.entries[2]
    # Plain http is accepted for loopback hosts (self-hosted endpoints).
    assert vllm.base_url == "http://127.0.0.1:8000/v1"
    assert read_api_key(vllm) == "secret-key-1"


def test_read_api_key_uses_inline_value(tmp_path: Path) -> None:
    config = load_models_config(_write_yaml(tmp_path, PROVIDER_YAML))
    assert read_api_key(config.entries[0]) == "inline-secret-1"


def test_read_api_key_rejects_inline_newline(tmp_path: Path) -> None:
    entry = ModelEntry(
        id="m",
        provider="p",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_path=tmp_path / "unused.env",
        api_key="bad\nkey",
    )
    with pytest.raises(SnowError) as exc:
        read_api_key(entry)
    assert exc.value.code == "model_api_key_invalid"


def test_http_base_url_rejected_for_non_loopback(tmp_path: Path) -> None:
    doc = yaml.safe_load(PROVIDER_YAML)
    doc["providers"][0]["base_url"] = "http://api.example.com/v1"
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as exc:
        load_models_config(path)
    assert exc.value.code == "model_config_invalid"
    assert "loopback" in " ".join(exc.value.next_steps)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda doc: doc["providers"][0].pop("api_key"), id="no-key"),
        pytest.param(
            lambda doc: doc["providers"][0].update({"api_key_file": "k.env"}),
            id="both-keys",
        ),
        pytest.param(lambda doc: doc["providers"][0].update({"id": "bad/slash"}), id="bad-id"),
        pytest.param(lambda doc: doc["providers"][0].update({"protocol": "grpc"}), id="protocol"),
        pytest.param(lambda doc: doc["providers"][0].update({"models": []}), id="no-models"),
    ],
)
def test_provider_section_validation_failures(
    tmp_path: Path, mutate: object
) -> None:
    doc = yaml.safe_load(PROVIDER_YAML)
    mutate(doc)  # type: ignore[operator]
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as exc:
        load_models_config(path)
    assert exc.value.code == "model_config_invalid"


def test_duplicate_namespaced_id_collides_with_flat_entry(tmp_path: Path) -> None:
    text = MIXED_YAML.replace("  - id: gpt-6-luna\n", "  - id: my-vllm/gpt-6-luna\n", 1)
    doc = yaml.safe_load(text)
    doc["providers"][0]["models"][0]["id"] = "gpt-6-luna"
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as exc:
        load_models_config(path)
    assert "Duplicate model id 'my-vllm/gpt-6-luna'" in exc.value.message


# ---- save_provider ----------------------------------------------------------------


def _provider_dict() -> dict[str, object]:
    return {
        "id": "deepseek",
        "name": "DeepSeek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "sk-deep-1",
        "models": [
            {"id": "deepseek-chat", "reasoning": False},
            {
                "id": "deepseek-reasoner",
                "reasoning": True,
                "reasoning_options": [{"type": "toggle"}],
            },
        ],
    }


def test_save_provider_creates_document(tmp_path: Path) -> None:
    path = tmp_path / "cfg" / "models.yaml"
    saved = save_provider(path, _provider_dict(), default_model="deepseek/deepseek-chat")
    assert saved == path
    config = load_models_config(path)
    assert [entry.id for entry in config.entries] == [
        "deepseek/deepseek-chat",
        "deepseek/deepseek-reasoner",
    ]
    assert config.default_id == "deepseek/deepseek-chat"
    assert read_api_key(config.entries[0]) == "sk-deep-1"
    assert_private(path, 0o600)


def test_save_provider_merges_and_replaces(tmp_path: Path) -> None:
    path = _write_config(tmp_path, MIXED_YAML)
    save_provider(path, _provider_dict(), default_model="deepseek/deepseek-chat")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    # The flat models, existing provider and the new default are preserved.
    assert [item["id"] for item in doc["models"]] == ["gpt-6-luna", "MiniMax-M3.1-flash"]
    assert [item["id"] for item in doc["providers"]] == ["my-vllm", "deepseek"]
    assert doc["default_model"] == "deepseek/deepseek-chat"
    save_provider(path, {**_provider_dict(), "api_key": "sk-deep-2"})
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [item["id"] for item in doc["providers"]] == ["my-vllm", "deepseek"]
    config = load_models_config(path)
    deepseek = next(e for e in config.entries if e.provider == "deepseek")
    assert read_api_key(deepseek) == "sk-deep-2"


def test_save_provider_invalid_mapping_keeps_file_intact(tmp_path: Path) -> None:
    path = _write_config(tmp_path, TWO_ENTRY_YAML)
    before = path.read_text(encoding="utf-8")
    broken = _provider_dict()
    broken["base_url"] = "definitely-not-a-url"
    with pytest.raises(SnowError) as exc:
        save_provider(path, broken)
    assert exc.value.code == "model_config_invalid"
    assert path.read_text(encoding="utf-8") == before


# ---- thinking choices --------------------------------------------------------------


def test_thinking_choices_effort_toggle_budget() -> None:
    entry = ModelEntry(
        id="m",
        provider="p",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_path=Path("/cfg/k.env"),
        reasoning=True,
        reasoning_options=(
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high", "low"]},
            {"type": "budget_tokens", "min": 2048},
        ),
    )
    choices = thinking_choices(entry)
    assert [(choice.kind, choice.label) for choice in choices] == [
        ("toggle", "thinking: on"),
        ("toggle", "thinking: off"),
        ("effort", "thinking: low"),
        ("effort", "thinking: high"),
        ("budget", "thinking: 2048 tokens"),
        ("budget", "thinking: 4096 tokens"),
        ("budget", "thinking: 8192 tokens"),
        ("budget", "thinking: 16384 tokens"),
    ]
    effort = choices[2]
    assert effort.effort == "low"
    assert choices[0].enabled is True
    assert choices[4].budget_tokens == 2048


def test_thinking_choices_empty_without_options() -> None:
    entry = ModelEntry(
        id="m",
        provider="p",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_path=Path("/cfg/k.env"),
    )
    assert thinking_choices(entry) == []


def test_group_by_provider_uses_display_name_and_order(tmp_path: Path) -> None:
    config = load_models_config(_write_yaml(tmp_path, MIXED_YAML))
    groups = group_by_provider(config.entries)
    assert [(label, [e.id for e in entries]) for label, entries in groups] == [
        ("openai", ["gpt-6-luna"]),
        ("minimax", ["MiniMax-M3.1-flash"]),
        ("my-vllm", ["my-vllm/qwen3-max"]),
    ]


def test_save_provider_keeps_existing_default_model(tmp_path: Path) -> None:
    path = _write_config(tmp_path, DEFAULT_YAML)  # default_model: MiniMax-M3.1-flash
    save_provider(path, _provider_dict(), default_model="deepseek/deepseek-chat")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    # An existing default_model always wins over the wizard's suggestion.
    assert doc["default_model"] == "MiniMax-M3.1-flash"
    config = load_models_config(path)
    assert config.default_id == "MiniMax-M3.1-flash"


def test_provider_empty_key_file_rejected(tmp_path: Path) -> None:
    doc = yaml.safe_load(PROVIDER_YAML)
    doc["providers"][0].pop("api_key")
    doc["providers"][0]["api_key_file"] = ""
    path = _write_yaml(tmp_path, yaml.safe_dump(doc))
    with pytest.raises(SnowError) as exc:
        load_models_config(path)
    assert exc.value.code == "model_config_invalid"
    assert "api_key_file" in exc.value.message


def _zhipu_replacement(models: list[dict]) -> dict[str, object]:
    return {
        "id": "zhipu",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key": "inline-secret-2",
        "models": models,
    }


def test_save_provider_replaces_dangling_default_with_suggestion(tmp_path: Path) -> None:
    path = _write_yaml(tmp_path, PROVIDER_YAML)  # default: zhipu/glm-4.7
    # Re-save zhipu without glm-4.7: the dangling default must not block the save.
    save_provider(
        path, _zhipu_replacement([{"id": "glm-5"}]), default_model="zhipu/glm-5"
    )
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["default_model"] == "zhipu/glm-5"
    assert load_models_config(path).default_id == "zhipu/glm-5"


_THINKING_YAML = """\
default_model: alpha
models:
  - id: alpha
    provider: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: alpha
    api_key_file: k.env
    reasoning: true
    reasoning_options:
      - type: effort
        values: [low, high]
  - id: beta
    provider: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: beta
    api_key_file: k.env
    reasoning: true
    reasoning_options:
      - type: effort
        values: [low, high]
"""


def test_remember_model_selection_persists_model_and_thinking(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _THINKING_YAML)
    high = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    remember_model_selection(path, "beta", high)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["default_model"] == "beta"
    assert doc["default_thinking"] == {"kind": "effort", "effort": "high"}
    assert {item["id"] for item in doc["models"]} == {"alpha", "beta"}
    assert select_model(load_models_config(path)).id == "beta"


def test_remember_model_selection_rejects_unknown_id_without_writing(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _THINKING_YAML)
    before = path.read_bytes()
    with pytest.raises(SnowError) as exc:
        remember_model_selection(path, "missing", None)
    assert exc.value.code == "model_config_invalid"
    assert path.read_bytes() == before


def test_remember_model_selection_clears_thinking_when_unset(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _THINKING_YAML)
    remember_model_selection(
        path, "alpha", ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    )
    remember_model_selection(path, "alpha", None)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["default_model"] == "alpha"
    assert "default_thinking" not in doc


def test_fresh_session_restores_saved_thinking_only_for_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "state"))
    path = _write_config(tmp_path, _THINKING_YAML)
    remember_model_selection(
        path, "alpha", ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = load_models_config(path)
    opened = open_or_resume_session(
        config=config,
        model_id=None,
        cwd=str(workspace),
        session_id=None,
        continue_latest=False,
        mode="chat",
    )
    try:
        assert opened.entry.id == "alpha"
        assert opened.thinking is not None and opened.thinking.effort == "high"
    finally:
        opened.controller.close()
    other = open_or_resume_session(
        config=config,
        model_id="beta",
        cwd=str(workspace),
        session_id=None,
        continue_latest=False,
        mode="chat",
    )
    try:
        assert other.entry.id == "beta"
        assert other.thinking is None
    finally:
        other.controller.close()


def test_save_provider_keeps_default_thinking_and_dangling_repair_drops_it(
    tmp_path: Path,
) -> None:
    path = _write_config(tmp_path, _THINKING_YAML)
    remember_model_selection(
        path, "alpha", ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    )
    save_provider(path, _provider_dict(), default_model="deepseek/deepseek-chat")
    kept = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert kept["default_model"] == "alpha"
    assert kept["default_thinking"]["effort"] == "high"

    dangling = _write_yaml(tmp_path / "dangling", PROVIDER_YAML)
    text = dangling.read_text(encoding="utf-8")
    dangling.write_text(
        "default_thinking:\n  kind: effort\n  effort: high\n" + text, encoding="utf-8"
    )
    save_provider(
        dangling, _zhipu_replacement([{"id": "glm-5"}]), default_model="zhipu/glm-5"
    )
    doc = yaml.safe_load(dangling.read_text(encoding="utf-8"))
    assert doc["default_model"] == "zhipu/glm-5"
    assert "default_thinking" not in doc


def test_save_provider_drops_dangling_default_without_suggestion(tmp_path: Path) -> None:
    path = _write_yaml(tmp_path, PROVIDER_YAML)
    save_provider(
        path, _zhipu_replacement([{"id": "glm-5"}]), default_model="zhipu/gone"
    )
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "default_model" not in doc
    config = load_models_config(path)
    assert config.default_id is None
    # The first entry becomes the implicit default.
    assert select_model(config).id == "zhipu/glm-5"


@pytest.mark.parametrize("value", [0, -1, True, 4096.0, None, "not-a-key", [1]])
def test_max_tokens_requires_positive_integer(tmp_path: Path, value: Any) -> None:
    model = _valid_entry(protocol="anthropic", max_tokens=value)
    path = _write_yaml(tmp_path, yaml.safe_dump({"models": [model]}))
    with pytest.raises(SnowError) as exc:
        load_models_config(path)
    assert exc.value.code == "model_config_invalid"
    assert exc.value.details["field"] == "max_tokens"
    assert "max_tokens" in exc.value.message
    assert "not-a-key" not in json.dumps(exc.value.to_dict())


@pytest.mark.parametrize("kind", ["budget_tokens", "toggle"])
def test_max_tokens_checks_all_thinking_levels_before_save(tmp_path: Path, kind: str) -> None:
    provider = {
        "id": "relay", "protocol": "anthropic", "base_url": "https://example.com",
        "api_key": "not-a-key",
        "models": [{"id": "a", "reasoning_options": [{"type": kind}], "max_tokens": 16384}],
    }
    path = tmp_path / "models.yaml"
    with pytest.raises(SnowError) as exc:
        save_provider(path, provider)
    assert not path.exists()
    assert exc.value.code == "model_config_invalid"
    assert exc.value.details["entry_id"] == "relay/a"
    assert "thinking.budget_tokens" in exc.value.message and "max_tokens" in exc.value.message
    assert "not-a-key" not in json.dumps(exc.value.to_dict())
    provider["models"][0]["max_tokens"] = 16385
    save_provider(path, provider)
    remember_model_selection(path, "relay/a", None)
    assert select_model(load_models_config(path)).max_tokens == 16385


def test_max_tokens_checks_inherited_and_model_thinking_templates(tmp_path: Path) -> None:
    provider = {
        "id": "relay", "protocol": "anthropic", "base_url": "https://example.com",
        "api_key": "not-a-key",
        "thinking_params": {"toggle": {"on": {"thinking": {"budget_tokens": 65536}}}},
        "models": [{"id": "a", "reasoning_options": [{"type": "toggle"}], "max_tokens": 65536}],
    }
    path = _write_yaml(tmp_path, yaml.safe_dump({"providers": [provider]}))
    with pytest.raises(SnowError, match="thinking.budget_tokens"):
        load_models_config(path)
    provider["models"][0]["thinking_params"] = {"toggle": {"on": {"max_tokens": 50000}}}
    with pytest.raises(SnowError, match="max_tokens"):
        save_provider(path, provider)
    provider["models"][0]["thinking_params"] = {"toggle": None}
    save_provider(path, provider)
    assert select_model(load_models_config(path)).max_tokens == 65536


def test_thinking_params_and_headers_parsed_and_merged(tmp_path: Path) -> None:
    yaml_text = """\
models:
  - id: custom-flat
    provider: custom
    protocol: anthropic
    base_url: https://api.example.com/anthropic
    model: claude-custom
    api_key_file: k.env
    thinking_params: enable_thinking
    headers:
      x-api-key: "{api_key}"
      anthropic-version: "2023-06-01"
providers:
  - id: zhipu
    protocol: openai
    base_url: https://open.bigmodel.cn/api/paas/v4
    api_key: secret-1
    thinking_params:
      toggle: provider_toggle
      effort: provider_effort
    headers:
      X-Provider: zhipu
      X-Shared: from-provider
    models:
      - id: glm-4.7
      - id: glm-5.2
        thinking_params:
          toggle: model_toggle
        headers:
          X-Shared: from-model
"""
    config = load_models_config(_write_config(tmp_path, yaml_text))
    flat, glm47, glm52 = config.entries
    assert flat.thinking_params == {"mode": "enable_thinking"}
    assert flat.headers == {"x-api-key": "{api_key}", "anthropic-version": "2023-06-01"}
    assert glm47.thinking_params == {
        "toggle": {"param": "provider_toggle"},
        "effort": {"param": "provider_effort"},
    }
    assert glm47.headers == {"X-Provider": "zhipu", "X-Shared": "from-provider"}
    assert glm52.thinking_params == {
        "toggle": {"param": "model_toggle"},
        "effort": {"param": "provider_effort"},
    }
    assert glm52.headers == {"X-Provider": "zhipu", "X-Shared": "from-model"}


def test_default_thinking_is_medium_else_the_first_choice() -> None:
    """A model with intensities always has one to run on; none without any."""

    def entry(*options: dict[str, Any]) -> ModelEntry:
        return ModelEntry(
            id="m",
            provider="p",
            protocol="openai",
            base_url="https://api.example.com/v1",
            model="m",
            api_key_path=Path("/cfg/k.env"),
            reasoning=True,
            reasoning_options=options,
        )

    levels = {"type": "effort", "values": ["low", "medium", "high", "max"]}
    assert default_thinking(entry(levels)).effort == "medium"
    # a model without a medium level starts on its first one
    assert default_thinking(entry({"type": "effort", "values": ["low", "high"]})).effort == "low"
    assert default_thinking(entry({"type": "toggle"})).enabled is True
    assert default_thinking(entry({"type": "budget_tokens", "min": 2048})).budget_tokens == 2048
    assert default_thinking(entry()) is None


def test_thinking_choices_tolerates_malformed_option_shapes() -> None:
    entry = ModelEntry(
        id="m",
        provider="p",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_path=Path("/cfg/k.env"),
        reasoning=True,
        reasoning_options=(
            {"type": "effort", "values": 123},  # non-iterable int
            {"type": "effort", "values": "high"},  # string instead of list
            {"type": "effort", "values": [None, "", "bad\nctrl", "medium"]},
            {"type": "budget_tokens", "min": True},  # bool is int subclass
            {"type": "budget_tokens", "min": 999999},  # above cap
        ),
    )
    choices = thinking_choices(entry)
    assert [c.label for c in choices if c.kind == "effort"] == ["thinking: medium"]
    valid_budgets = (1024, 2048, 4096, 8192, 16384)
    assert all(c.budget_tokens in valid_budgets for c in choices if c.kind == "budget")

