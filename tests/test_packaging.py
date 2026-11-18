"""Packaging metadata: dual console_scripts for the same CLI main."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

ENTRYPOINT_TARGET = "snow_agent.entrypoints.cli:main"
EXPECTED_SCRIPTS = {"snow": ENTRYPOINT_TARGET, "snow-agent": ENTRYPOINT_TARGET}


def _load_project_scripts() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    path = root / "pyproject.toml"
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        tomllib = pytest.importorskip("tomllib")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    scripts = data.get("project", {}).get("scripts")
    assert isinstance(scripts, dict), "pyproject.toml must declare [project.scripts]"
    return {str(k): str(v) for k, v in scripts.items()}


def test_project_scripts_expose_snow_and_snow_agent() -> None:
    scripts = _load_project_scripts()
    assert scripts == EXPECTED_SCRIPTS


def test_console_script_target_is_callable() -> None:
    module_name, _, attr = ENTRYPOINT_TARGET.partition(":")
    module = importlib.import_module(module_name)
    main = getattr(module, attr)
    assert callable(main)
