"""Execution-device defaults for new delegated tasks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError
from .model_selection import ModelSelection, optional_config_fields, validate_for_agent

TEMPLATE = """# Ordered model choices for new tasks. Empty lists use the harness default.
# Example (replace the grok-build entry below to enable it)
# grok-build:
#   - {model: auto, effort: high, fast: true}
#   - {model: grok-4.7}
#   - {model: composer-2.5}
# OpenCode accepts provider/model. Snow and Codex also accept a provider field.
snow: []
codex: []
opencode: []
claude-code: []
antigravity: []
grok-build: []
zcode: []
"""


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
    return _load(base_dir / "task_config.yaml", agent, create=True)[1]


def inspect_task_config(base_dir: Path, agent: str) -> dict[str, Any]:
    """Describe the effective YAML entries without initializing the state directory."""
    path = base_dir / "task_config.yaml"
    key, choices = _load(path, agent, create=False)
    entries = []
    for choice in choices:
        entry = choice.to_json()
        if "reasoning" in entry:
            entry["effort"] = entry.pop("reasoning")
        entries.append(entry)
    return {
        "path": str(path.absolute()),
        "exists": path.exists(),
        "key": key,
        "entries": entries,
        "required_fields": ["model"],
        "optional_fields": optional_config_fields(agent),
        "example_yaml": f"{key}:\n  - model: '<first-model-id>'\n  - model: '<fallback-model-id>'",
        "models_command": f"snow-agent delegate models --agent {agent} --json",
    }


def _load(
    path: Path, agent: str, *, create: bool,
) -> tuple[str, tuple[ModelSelection, ...]]:
    import yaml

    default_key = "grok-build" if agent in GROK_BUILD_NAMES else agent
    location = path.name
    try:
        if not path.exists():
            if not create:
                return default_key, ()
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(TEMPLATE)
                return default_key, ()
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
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
        location = f"{path.name} / {keys[0]}"
        rows = data[keys[0]]
        if not isinstance(rows, list):
            raise ValueError("expected a list of models")
        result = []
        for index, row in enumerate(rows, 1):
            location = f"{path.name} / {keys[0]} entry {index}"
            result.append(_candidate(agent, row))
        return keys[0], tuple(result)
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError) as exc:
        problem = "cannot read YAML"
        if mark := getattr(exc, "problem_mark", None):
            problem += f" on line {mark.line + 1}"
    except (ValueError, SnowError) as exc:
        problem = str(exc)
    raise SnowError(
        "task_config_invalid", f"{location}: {problem}.",
        details={} if create else {"path": str(path.absolute())},
        next_steps=("Correct task_config.yaml on the execution device or specify a task model.",),
    )
