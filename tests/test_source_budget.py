"""Default gate for the production source budget."""

from __future__ import annotations

import runpy
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "script" / "check_source_budget.py"
checker = runpy.run_path(str(SCRIPT))


def test_production_source_budget() -> None:
    oversized = checker["check_budget"](checker["SOURCE_ROOT"])
    assert not oversized, "\n".join(
        f"{path}: {size} bytes (+{size - checker['LIMIT_BYTES']} over budget)"
        for path, size in oversized
    )
