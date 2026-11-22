"""Default gate and executable contract for the production source budget."""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "script" / "check_source_budget.py"
checker = runpy.run_path(str(SCRIPT))


def test_production_source_budget() -> None:
    oversized = checker["check_budget"](checker["SOURCE_ROOT"])
    assert not oversized, "\n".join(
        f"{path}: {size} bytes (+{size - checker['LIMIT_BYTES']} over budget)"
        for path, size in oversized
    )


def test_source_budget_cli_counts_bytes_and_reports_all_violations(tmp_path: Path) -> None:
    root = tmp_path / "src" / "snow_agent"
    files = {
        "a.py": b"a" * 51_200,
        "runtime/new/nested_module.py": b"a" * 51_201,
        "core/thinking_mappings.yaml": ("思" * 17_067).encode("utf-8"),
        "adapters/bridge.mjs": b"a" * 51_202,
        "runtime/resources/schema.sql": b"a" * 51_203,
        "core/unrecognized.data": b"a" * 51_204,
        "core/__pycache__/cached.pyc": b"a" * 51_205,
        ".ruff_cache/build.bin": b"a" * 51_206,
    }
    for relative, payload in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    outside = tmp_path / "docs" / "guide.md"
    outside.parent.mkdir()
    outside.write_bytes(b"a" * 51_207)

    command = [sys.executable, str(SCRIPT), "--root", str(root)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    paths = [
        ("adapters/bridge.mjs", 51_202),
        ("core/thinking_mappings.yaml", 51_201),
        ("core/unrecognized.data", 51_204),
        ("runtime/new/nested_module.py", 51_201),
        ("runtime/resources/schema.sql", 51_203),
    ]
    assert result.stdout.splitlines() == [
        f"{root / relative}: {size} bytes (+{size - 51_200} over 51200)" for relative, size in paths
    ]
    for relative, _size in paths:
        (root / relative).unlink()
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert result.stdout == ""
