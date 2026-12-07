"""Config services: ``init``, the read-only configuration views and ``doctor``."""

from __future__ import annotations

from typing import Any

from ..config import ConfigStore


def init_config(store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).init()


def config_paths() -> dict[str, Any]:
    """Read-only view over the core configuration and runtime paths."""
    from ..config_inspect import inspect_paths

    return inspect_paths()


def config_show(
    section: str = "all", models_config_path: str | None = None
) -> dict[str, Any]:
    """Read-only, redacted effective-configuration view."""
    from ..config_inspect import inspect_config

    return inspect_config(section=section, models_config_path=models_config_path)


def run_doctor(
    *,
    only: str | None = None,
    network: bool = False,
    config_path: str | None = None,
    timeout: str | None = None,
) -> dict[str, Any]:
    """The structured offline-first diagnostic tree."""
    from ..doctor import parse_probe_timeout
    from ..doctor import run_doctor as _run_doctor

    return _run_doctor(
        only=only,
        network=network,
        config_path=config_path,
        timeout_s=parse_probe_timeout(timeout),
    )
