"""Snow's configured catalog and non-interactive command contract."""

import io
import json
import sys

import pytest

from snow_agent.adapters.snow import selection_args
from snow_agent.cli.app import run_cli
from snow_agent.core.agent_adapters import probe_target
from snow_agent.core.errors import SnowError
from snow_agent.core.model_selection import ModelSelection, validate_for_agent

CONFIG = """\
default_model: lab/second
default_thinking: {kind: effort, effort: high}
models:
  - id: alias
    provider: lab
    protocol: openai
    model: first
    base_url: http://localhost:1234
    api_key_file: key.txt
providers:
  - id: lab
    protocol: openai
    base_url: http://localhost:1234
    api_key_file: key.txt
    models:
      - id: second
        reasoning: true
        reasoning_options:
          - {type: effort, values: [low, high]}
      - id: third
        reasoning: true
        reasoning_options:
          - {type: toggle}
"""


def test_snow_catalog_and_probe(snow_config, capsys):
    assert not probe_target("snow").available
    assert run_cli(["delegate", "models", "--agent", "snow", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "agent_catalog_unavailable"
    snow_config.mkdir(exist_ok=True)
    (snow_config / "models.yaml").write_text(CONFIG)
    assert not probe_target("snow").available
    assert run_cli(["agent", "models", "--json"]) == 0
    models = json.loads(capsys.readouterr().out)["models"]
    assert [row["id"] for row in models] == ["alias", "lab/second", "lab/third"]
    assert models[1]["default"] and models[1]["default_reasoning"] == "high"
    assert models[1]["reasoning_levels"] == ["low", "high"]
    assert run_cli(["delegate", "models", "--agent", "snow", "--json"]) == 0
    output = capsys.readouterr().out
    assert "key.txt" not in output and "localhost" not in output
    catalog = json.loads(output)["catalog"]
    assert catalog["default"] == {"provider": "lab", "model": "lab/second", "reasoning": "high"}
    rows = catalog["providers"][0]["models"]
    assert [row["model"] for row in rows] == [m["id"] for m in models]
    assert rows[2]["reasoning"] == ["on", "off"]
    (snow_config / "key.txt").write_text("private-key")
    assert probe_target("snow").available
    assert "private-key" not in repr(probe_target("snow"))
    assert selection_args(ModelSelection()) == []
    assert selection_args(ModelSelection(provider="lab", model="alias")) == ["--model", "alias"]
    assert selection_args(ModelSelection(provider="lab", model="second", reasoning="low")) == [
        "--model",
        "lab/second",
        "--reasoning",
        "low",
    ]
    with pytest.raises(SnowError, match="agent_model_invalid"):
        selection_args(ModelSelection(provider="other", model="alias"))
    with pytest.raises(SnowError, match="invalid_model_selection"):
        validate_for_agent("snow", ModelSelection(provider="lab"))
    with pytest.raises(SnowError, match="model_option_unsupported"):
        validate_for_agent("snow", ModelSelection(fast=True))


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        (["--task", "text"], "unknown_option"),
        (["--task-stdin"], "unknown_option"),
        (["--goal=text"], "invalid_option_value"),
        (["--check", "true"], "invalid_arguments"),
        ([], "invalid_task_input"),
        (["--reasoning", "invalid"], "invalid_reasoning"),
    ],
)
def test_task_stdin_errors(snow_config, monkeypatch, capsys, extra, error):
    snow_config.mkdir()
    (snow_config / "models.yaml").write_text(CONFIG)
    monkeypatch.setattr(sys, "stdin", io.StringIO("hello" if extra else "  \n"))
    assert run_cli(["agent", "run", *extra, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == error
