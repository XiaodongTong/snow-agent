"""Data-driven translation of thinking settings into provider parameters."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from .agent_models import ModelEntry, ThinkingChoice

#: OpenAI model id that needs ``reasoning_effort="none"`` on tool calls.
_REASONING_NONE_MODEL = "gpt-6-luna"


_THINKING_MAPPINGS_PATH = Path(__file__).with_name("thinking_mappings.yaml")
_CACHED_THINKING_MAPPINGS: dict[str, Any] | None = None


def load_thinking_mappings(path: Path | None = None) -> dict[str, Any]:
    """Load the thinking-parameter translation table from YAML data."""
    global _CACHED_THINKING_MAPPINGS
    if path is None and _CACHED_THINKING_MAPPINGS is not None:
        return _CACHED_THINKING_MAPPINGS
    target = path if path is not None else _THINKING_MAPPINGS_PATH
    loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    table = dict(loaded) if isinstance(loaded, Mapping) else {}
    if path is None:
        _CACHED_THINKING_MAPPINGS = table
    return table


def _set_dotted_path(target: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Set ``path`` (dotted keys create nested dicts) to ``value`` in ``target``."""
    segments = [seg for seg in path.split(".") if seg]
    if not segments:
        return target
    cursor = target
    for seg in segments[:-1]:
        existing = cursor.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            cursor[seg] = existing
        cursor = existing
    cursor[segments[-1]] = value
    return target


def _substitute_template(template: Any, value: Any) -> Any:
    if template == "$value":
        return value
    if isinstance(template, Mapping):
        return {k: _substitute_template(v, value) for k, v in template.items()}
    if isinstance(template, list):
        return [_substitute_template(item, value) for item in template]
    return copy.deepcopy(template)


def _apply_param_rule(rule: Mapping[str, Any], value: Any) -> dict[str, Any]:
    template = rule.get("template")
    if isinstance(template, Mapping):
        return _substitute_template(template, value)
    param = rule.get("param")
    if isinstance(param, str) and param:
        return _set_dotted_path({}, param, value)
    return {}


def translate_thinking_params(
    entry: ModelEntry,
    tool_schemas: Sequence[Mapping[str, Any]],
    thinking: ThinkingChoice | None,
    *,
    mappings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate ``thinking`` into request body fields purely from mapping data.

    Resolution order:
    1. Built-in provider → mode lookup in ``thinking_mappings.yaml`` (defaulting
       to ``anthropic_default`` for ``anthropic`` protocol entries or
       ``default_mode`` for ``openai`` protocol entries).
    2. Per-provider and per-model ``thinking_params`` overrides from
       ``models.yaml`` (stored on :attr:`ModelEntry.thinking_params`).
    """
    if thinking is None:
        if entry.protocol == "openai" and entry.model == _REASONING_NONE_MODEL and tool_schemas:
            return {"reasoning_effort": "none"}
        return {}

    table = mappings if mappings is not None else load_thinking_mappings()
    modes = table.get("modes")
    modes = modes if isinstance(modes, Mapping) else {}
    providers = table.get("providers")
    providers = providers if isinstance(providers, Mapping) else {}
    fallback_mode = (
        "anthropic_default"
        if entry.protocol == "anthropic"
        else str(table.get("default_mode") or "passthrough")
    )
    mode_name = (
        "anthropic_default"
        if entry.protocol == "anthropic"
        else str(providers.get(entry.provider) or fallback_mode)
    )

    override = entry.thinking_params
    if isinstance(override, str):
        override = {"mode": override}
    if isinstance(override, Mapping) and isinstance(override.get("mode"), str):
        mode_name = override["mode"]

    base_mode = modes.get(mode_name)
    if not isinstance(base_mode, Mapping):
        base_mode = modes.get(fallback_mode)
    rules: dict[str, Any] = dict(base_mode) if isinstance(base_mode, Mapping) else {}

    if isinstance(override, Mapping):
        for key in ("effort", "toggle", "budget"):
            if key in override:
                rules[key] = override[key]
            elif key == "budget" and "budget_tokens" in override:
                rules["budget"] = override["budget_tokens"]

    rule = rules.get(thinking.kind)
    if rule is None or rule is False:
        return {}
    if isinstance(rule, str):
        rule = {"param": rule}
    if not isinstance(rule, Mapping):
        return {}

    if thinking.kind == "effort":
        if not thinking.effort:
            return {}
        val: Any = thinking.effort
        value_map = rule.get("values")
        if isinstance(value_map, Mapping):
            val = value_map.get(val, val)
        return _apply_param_rule(rule, val)

    if thinking.kind == "toggle":
        if thinking.enabled is None:
            return {}
        branch_key = "on" if thinking.enabled else "off"
        bool_key = True if thinking.enabled else False
        has_branch = branch_key in rule or bool_key in rule
        branch_val = (
            rule[branch_key]
            if branch_key in rule
            else (rule[bool_key] if bool_key in rule else thinking.enabled)
        )
        param = rule.get("param")
        if isinstance(param, str) and param:
            if has_branch and branch_val is None:
                return {}
            return _set_dotted_path({}, param, branch_val)
        if has_branch and isinstance(branch_val, Mapping):
            return copy.deepcopy(dict(branch_val))
        return {}

    if thinking.kind == "budget":
        if not thinking.budget_tokens:
            return {}
        budget = int(thinking.budget_tokens)
        cap = rule.get("max")
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            budget = min(budget, cap)
        return _apply_param_rule(rule, budget)

    return {}
