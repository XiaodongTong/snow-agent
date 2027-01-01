"""Execution-device defaults for new delegated tasks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import CONFIG_FILENAME, read_section
from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError
from .model_selection import ModelSelection, optional_config_fields, validate_for_agent


def _candidate(agent: str, row: object) -> ModelSelection:
    if not isinstance(row, dict) or not all(isinstance(key, str) for key in row):
        raise ValueError("expected a mapping with a model ID")
    values = {key.lower(): value for key, value in row.items()}
    if len(values) != len(row) or values.keys() - {"model", "effort", "fast", "provider"}:
        raise ValueError("expected model and optional provider, effort, fast")
    for field in ("model", "effort", "provider"):
        if field != "model" and field not in values:
            continue
        value = values.get(field)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError(f"{field} must be a nonempty string")
    if not isinstance(values.get("fast", False), bool):
        raise ValueError("fast must be true or false")
    selection = ModelSelection.from_params(
        model=values["model"], provider=values.get("provider"),
        reasoning=values.get("effort"), fast=values.get("fast", False),
    )
    validate_for_agent(agent, selection)
    return selection


def task_defaults(base_dir: Path, agent: str) -> tuple[ModelSelection, ...]:
    """Read only the selected harness. An explicit request bypasses this entirely."""
    path = base_dir / CONFIG_FILENAME
    return _parse(path, _read(path, migrate=True), agent)[1]


def inspect_task_config(base_dir: Path, agent: str) -> dict[str, Any]:
    """Describe the effective YAML entries without initializing the state directory."""
    path = base_dir / CONFIG_FILENAME
    key, choices = _parse(path, _read(path, migrate=False), agent)
    return {
        "path": str(path.absolute()),
        "exists": path.exists(),
        "key": key,
        "entries": _entries(choices),
        "required_fields": ["model"],
        "optional_fields": optional_config_fields(agent),
        "example_yaml": (
            f"task_config:\n  {key}:\n"
            "    - model: '<first-model-id>'\n    - model: '<fallback-model-id>'"
        ),
        "models_command": f"snow-agent delegate models --agent {agent} --json",
    }


def _entries(choices: tuple[ModelSelection, ...]) -> list[dict[str, Any]]:
    entries = []
    for choice in choices:
        entry = choice.to_json()
        if "reasoning" in entry:
            entry["effort"] = entry.pop("reasoning")
        entries.append(entry)
    return entries


def task_config_entries(path: Path, data: Any) -> dict[str, list[dict[str, Any]]]:
    """Validate and project all targets from a single inspection snapshot."""
    if not isinstance(data, dict) or not all(isinstance(agent, str) for agent in data):
        raise SnowError("task_config_invalid", "Expected a mapping of agent names.")
    return {agent: _entries(_parse(path, data, agent)[1]) for agent in data}


def _read(path: Path, *, migrate: bool) -> Any:
    try:
        return read_section(path, "task_config", migrate=migrate)
    except (SnowError, OSError) as err:
        raise _invalid(path, "Cannot read task_config from config.yaml.") from err


def _invalid(path: Path, message: str) -> SnowError:
    return SnowError(
        "task_config_invalid", message,
        details={"path": str(path.absolute())},
        next_steps=("Correct task_config in config.yaml or specify a task model.",),
    )


def _parse(
    path: Path, data: Any, agent: str,
) -> tuple[str, tuple[ModelSelection, ...]]:
    default_key = "grok-build" if agent in GROK_BUILD_NAMES else agent
    location = f"{path.name} / task_config"
    try:
        if data is None:
            return default_key, ()
        if not isinstance(data, dict):
            raise ValueError("expected a mapping of agent names to lists")
        names = GROK_BUILD_NAMES if agent in GROK_BUILD_NAMES else (agent,)
        keys = [key for key in names if key in data]
        if not keys:
            return default_key, ()
        if len(keys) > 1:
            raise ValueError("use only one of grok-build, grok or cursor")
        location = f"{path.name} / task_config / {keys[0]}"
        rows = data[keys[0]]
        if not isinstance(rows, list):
            raise ValueError("expected a list of models")
        result = []
        for index, row in enumerate(rows, 1):
            location = f"{path.name} / task_config / {keys[0]} entry {index}"
            result.append(_candidate(agent, row))
        return keys[0], tuple(result)
    except (ValueError, SnowError) as exc:
        raise _invalid(path, f"{location}: {exc}.") from exc
