"""Snow state directory and section-based user configuration."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from . import platform_fs as fs
from .config_yaml import atomic_write_yaml, locked_yaml
from .errors import SnowError

CONFIG_FILENAME = "config.yaml"
_LEGACY_FILES = {
    "task_config": "task_config.yaml",
    "web_search": "search.yaml",
    "decision_model": "decision_model.yaml",
}
CONFIG_DIR_ENV = "SNOW_AGENT_CONFIG_DIR"
DEFAULT_CONFIG_DIRNAME = ".snow-agent"
DEV_CONFIG_DIRNAME = ".snow-agent-dev"


def is_dev_runtime(package_file: str | Path | None = None) -> bool:
    """Return True when snow_agent runs directly from a source checkout."""
    path = Path(package_file if package_file is not None else __file__).resolve()
    # Checkout layout: <repo>/src/snow_agent/core/config.py
    src_dir = path.parent.parent.parent
    return src_dir.name == "src" and (src_dir.parent / "pyproject.toml").is_file()


def default_config_dir() -> Path:
    """Default state directory: ``~/.snow-agent-dev`` in dev, ``~/.snow-agent`` in release."""
    dirname = DEV_CONFIG_DIRNAME if is_dev_runtime() else DEFAULT_CONFIG_DIRNAME
    return Path.home() / dirname


def resolve_config_dir(base_dir: str | Path | None = None) -> Path:
    """Resolve the active state directory: explicit arg > ``SNOW_AGENT_CONFIG_DIR`` > default."""
    if base_dir is not None:
        return Path(base_dir)
    env_dir = os.environ.get(CONFIG_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    return default_config_dir()


def ensure_state_layout(base_dir: str | Path) -> None:
    """Create the state directory (owner-only) without touching any file."""
    directory = Path(base_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fs.chmod_private(directory, 0o700)


class ConfigStore:
    """Locate user configuration and prepare private state directories."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self.base_dir = resolve_config_dir(base_dir)

    @property
    def config_path(self) -> Path:
        return self.base_dir / CONFIG_FILENAME

    def ensure_layout(self) -> None:
        """Create the config directory if needed and enforce owner-only access."""
        ensure_state_layout(self.base_dir)


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as err:
        raise SnowError("config_invalid", f"Cannot read YAML from {path}.") from err


def _document(path: Path) -> dict[str, Any]:
    data = _read_yaml(path)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SnowError("config_invalid", f"Expected a YAML mapping in {path}.")
    return data


@contextmanager
def edit_config(path: Path, section: str):
    """Merge missing sections and commit a validated update under one lock."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked_yaml(path, "config.lock"):
        document = _document(path)
        for key, filename in _LEGACY_FILES.items():
            if key in document:
                continue
            try:
                value = _read_yaml(path.parent / filename)
            except SnowError:
                if key == section:
                    raise
                continue
            if value is not None:
                document[key] = value
        yield document
        atomic_write_yaml(path, yaml.safe_dump(document, sort_keys=False, allow_unicode=True))


def read_section(path: Path, section: str, *, migrate: bool = True) -> Any:
    """Read-only inspections can preview settings without writing or locking."""
    document = _document(path)
    if section in document:
        return document[section]
    legacy = _LEGACY_FILES.get(section)
    if legacy is None:
        return None
    source = path.parent / legacy
    if not migrate:
        return _read_yaml(source)
    if not source.is_file():
        return None
    with edit_config(path, section) as merged:
        return merged.get(section)
