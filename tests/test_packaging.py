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


def test_runtime_dependency_closure_excludes_httpx_and_fits_size_budget() -> None:
    """Acceptance #2: httpx removed from runtime dependency closure; closure <= 120 MB."""
    import importlib.metadata as md

    from packaging.requirements import Requirement

    root = Path(__file__).resolve().parents[1]
    path = root / "pyproject.toml"
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        tomllib = pytest.importorskip("tomllib")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    raw_deps = data.get("project", {}).get("dependencies") or []
    direct_names = [Requirement(dep).name.lower().replace("_", "-") for dep in raw_deps]

    assert "httpx" not in direct_names
    assert "anthropic" in direct_names
    assert "httpx2" in direct_names
    assert "openai" in direct_names

    seen: set[str] = set()
    queue = list(direct_names)
    while queue:
        pkg = queue.pop(0)
        norm = pkg.lower().replace("_", "-")
        if norm in seen:
            continue
        seen.add(norm)
        dist = md.distribution(pkg)
        for raw in dist.requires or []:
            req = Requirement(raw)
            if req.marker and not req.marker.evaluate():
                continue
            queue.append(req.name)

    assert "httpx" not in seen
    assert "httpcore" not in seen
    assert "anthropic" in seen
    assert "httpx2" in seen

    total_bytes = 0
    for pkg in seen:
        dist = md.distribution(pkg)
        base = Path(dist.locate_file(""))
        for file_path in dist.files or []:
            full = base / file_path
            if full.is_file():
                total_bytes += full.stat().st_size

    total_mb = total_bytes / (1024 * 1024)
    assert total_mb <= 120.0, f"runtime dependency closure is {total_mb:.2f} MB (> 120 MB)"

