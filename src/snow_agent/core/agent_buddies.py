"""Configuration for read-only chat companion agents (Buddies)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import resolve_config_dir

CONFIG_FILENAME = "buddies.yaml"
ALLOWED_TOOLS = frozenset({"Glob", "Grep", "Read", "WebFetch", "WebSearch"})
DEFAULT_COLORS = ("#8B7CF6", "#2DD4BF", "#F4B942", "#E879A8", "#56A7D8")


@dataclass(frozen=True)
class BuddyConfig:
    name: str
    model: str
    color: str
    tools: tuple[str, ...]
    on_main_reply: bool
    prompt: str


def buddies_path(config_dir: str | Path | None = None) -> Path:
    return resolve_config_dir(config_dir) / CONFIG_FILENAME


def load_buddies(config_dir: str | Path | None = None) -> tuple[BuddyConfig, ...]:
    """Load valid entries; unknown tool names are ignored by design."""
    path = buddies_path(config_dir)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except (OSError, yaml.YAMLError):
        return ()
    if not isinstance(raw, dict) or not isinstance(raw.get("buddies"), list):
        return ()
    result: list[BuddyConfig] = []
    names: set[str] = set()
    for index, item in enumerate(raw["buddies"]):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        model = item.get("model")
        prompt = item.get("prompt", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", name):
            continue
        if name.casefold() in names or not isinstance(model, str) or not model.strip():
            continue
        if not isinstance(prompt, str):
            continue
        names.add(name.casefold())
        color = item.get("color")
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = DEFAULT_COLORS[index % len(DEFAULT_COLORS)]
        raw_tools = item.get("tools", ())
        requested = {
            value.casefold() for value in raw_tools if isinstance(value, str)
        } if isinstance(raw_tools, list) else set()
        tools = tuple(tool for tool in ("Glob", "Grep", "Read", "WebFetch", "WebSearch")
                      if tool.casefold() in requested)
        result.append(BuddyConfig(
            name=name, model=model.strip(), color=color,
            tools=tools, on_main_reply=bool(item.get("on_main_reply", True)),
            prompt=prompt.strip(),
        ))
    return tuple(result)


def buddy_by_name(configs: tuple[BuddyConfig, ...], name: str) -> BuddyConfig | None:
    return next((buddy for buddy in configs if buddy.name.casefold() == name.casefold()), None)


__all__ = ["ALLOWED_TOOLS", "BuddyConfig", "buddy_by_name", "buddies_path", "load_buddies"]
