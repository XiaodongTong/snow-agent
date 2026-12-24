"""Check the byte budget of every maintained file distributed with Snow."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

LIMIT_BYTES = 50 * 1024
SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "snow_agent"
CACHE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache"}
IGNORED_FILES = {".DS_Store"}


def production_files(root: Path) -> list[Path]:
    """Find package files, including runtime resources of any extension."""
    if not root.is_dir():
        raise FileNotFoundError(f"source directory not found: {root}")

    def raise_walk_error(error: OSError) -> None:
        raise error

    paths = []
    for directory, subdirectories, filenames in os.walk(root, onerror=raise_walk_error):
        subdirectories[:] = [name for name in subdirectories if name not in CACHE_DIRS]
        paths.extend(Path(directory, name) for name in filenames if name not in IGNORED_FILES)
    return sorted(paths)


def check_budget(root: Path) -> list[tuple[Path, int]]:
    oversized = []
    for path in production_files(root):
        relative = path.relative_to(root)
        if "vendor" in relative.parent.parts:
            continue
        size = path.stat().st_size
        if size > LIMIT_BYTES:
            oversized.append((relative, size))
    return oversized


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=SOURCE_ROOT, type=Path, help="package source directory")
    root = parser.parse_args().root
    try:
        oversized = check_budget(root)
    except OSError as error:
        parser.exit(1, f"{error}\n")
    for path, size in oversized:
        print(f"{root / path}: {size} bytes (+{size - LIMIT_BYTES} over {LIMIT_BYTES})")
    return int(bool(oversized))


if __name__ == "__main__":
    raise SystemExit(main())
