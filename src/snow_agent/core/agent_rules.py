"""User-authored chat rules, scoped to resolved workspace directories."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml, locked_yaml
from .errors import SnowError


@dataclass(frozen=True)
class Rule:
    id: str
    path: str | None
    prompt: str


def rules_path() -> Path:
    return resolve_config_dir() / "rules.yaml"


def directory(value: str) -> str:
    """Resolve relative paths at configuration time, including symlinks."""
    try:
        if value.strip():
            path = Path(value).expanduser().resolve()
            if not path.exists() or path.is_dir():
                return str(path)
    except (OSError, RuntimeError, ValueError):
        pass
    raise SnowError(
        "invalid_arguments",
        "Expected a workspace directory path.",
        next_steps=("Provide a non-empty directory path, for example '.'.",),
    )


def valid_prompt(text: object) -> bool:
    return isinstance(text, str) and bool(text.strip()) and "\x00" not in text


def _parse(data: object) -> list[Rule]:
    if not isinstance(data, dict) or set(data) != {"rules"} or not isinstance(data["rules"], list):
        raise ValueError
    rules = []
    seen = set()
    for item in data["rules"]:
        if not isinstance(item, dict) or item.keys() - {"id", "path", "prompt"}:
            raise ValueError
        key, scope, prompt = item.get("id"), item.get("path"), item.get("prompt")
        if not isinstance(key, str) or not re.fullmatch(r"\w[\w.-]*", key) or key in seen:
            raise ValueError
        if scope is not None and (
            not isinstance(scope, str)
            or not Path(scope).is_absolute()
            or ".." in Path(scope).parts
            or "\x00" in scope
        ):
            raise ValueError
        if not valid_prompt(prompt):
            raise ValueError
        prompt.encode("utf-8")
        if scope:
            scope.encode("utf-8")
        seen.add(key)
        rules.append(Rule(key, scope, prompt))
    return rules


def load_rules(path: Path) -> list[Rule]:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
        return _parse(yaml.safe_load(text))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as err:
        raise SnowError(
            "rules_config_invalid",
            f"Cannot load chat rules from {path}.",
            next_steps=(
                "Check file access and YAML. Each entry under rules needs a unique id,"
                " a non-empty prompt and optionally an absolute directory path.",
            ),
            details={"config_path": str(path)},
        ) from err


@contextmanager
def edit_rules(path: Path) -> Iterator[list[Rule]]:
    import yaml

    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with locked_yaml(path, "rules.lock"):
            rules = load_rules(path)
            yield rules
            data = {"rules": [asdict(rule) for rule in rules]}
            atomic_write_yaml(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    except OSError as err:
        raise SnowError(
            "rules_write_failed",
            f"Cannot save chat rules to {path}.",
            next_steps=("Check configuration directory permissions and free space.",),
            details={"config_path": str(path)},
        ) from err


def matching_rules(rules: list[Rule], workspace: Path) -> list[Rule]:
    # Stable sort keeps insertion order within each scope.
    matches = [r for r in rules if r.path is None or workspace.is_relative_to(r.path)]
    return sorted(matches, key=lambda r: len(Path(r.path).parts) if r.path else 0)


def chat_rules(workspace: Path) -> str:
    """Build only the matching section of the user-level session primer."""
    rules = matching_rules(load_rules(rules_path()), workspace)
    if not rules:
        return ""
    sections = [
        "## User rules for this workspace\n"
        "Follow these preferences unless the user's current request overrides them."
        " More specific directories take precedence in case of conflict."
        " Respect the active mode and tool restrictions."
    ]
    for rule in rules:
        sections.append(f"### {rule.path or 'Global'}\n{rule.prompt}")
    return "\n\n".join(sections)
