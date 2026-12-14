"""Offline management of the built-in chat's user rules."""

from __future__ import annotations

import secrets
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..agent_rules import (
    Rule,
    directory,
    edit_rules,
    load_rules,
    matching_rules,
    rules_path,
    valid_prompt,
)
from ..errors import SnowError


def agent_rules_list(*, cwd: str | None = None) -> dict[str, Any]:
    config = rules_path()
    rules = load_rules(config)
    if cwd is not None:
        rules = matching_rules(rules, Path(directory(cwd)))
    return {"config_path": str(config), "rules": [asdict(r) for r in rules]}


def _prompt(text: str) -> str:
    if not valid_prompt(text):
        raise SnowError(
            "invalid_arguments",
            "The rule prompt must contain non-blank text.",
            next_steps=("Provide the instruction with --prompt TEXT.",),
        )
    return text


def agent_rules_add(*, prompt: str, path: str | None = None) -> dict[str, Any]:
    config = rules_path()
    rule = Rule(
        secrets.token_hex(6), directory(path) if path is not None else None, _prompt(prompt)
    )
    with edit_rules(config) as rules:
        rules.append(rule)
    return {"config_path": str(config), "rule": asdict(rule)}


def _index(rules: list[Rule], rule_id: str) -> int:
    for index, rule in enumerate(rules):
        if rule.id == rule_id:
            return index
    raise SnowError(
        "rule_not_found",
        "No chat rule has this ID.",
        next_steps=("Run 'snow-agent agent rules list' to find the rule ID.",),
    )


def agent_rules_update(
    rule_id: str, *, prompt: str | None = None, path: str | None = None, global_scope: bool = False
) -> dict[str, Any]:
    if (prompt is None and path is None and not global_scope) or (
        global_scope and path is not None
    ):
        raise SnowError(
            "invalid_arguments",
            "Choose a prompt or a single scope to update.",
            next_steps=("Use --prompt TEXT and/or one of --path DIR or --global.",),
        )
    config = rules_path()
    with edit_rules(config) as rules:
        index = _index(rules, rule_id)
        old = rules[index]
        scope = None if global_scope else old.path
        rule = Rule(
            old.id,
            directory(path) if path is not None else scope,
            _prompt(prompt) if prompt is not None else old.prompt,
        )
        rules[index] = rule
    return {"config_path": str(config), "rule": asdict(rule)}


def agent_rules_remove(rule_id: str) -> dict[str, Any]:
    config = rules_path()
    with edit_rules(config) as rules:
        rules.pop(_index(rules, rule_id))
    return {"config_path": str(config), "removed": rule_id}
