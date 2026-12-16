"""External check. The model does not see this output."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _source_changes(status: str) -> list[str]:
    paths = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if "__pycache__" in path or path.endswith(".pyc"):
            continue
        paths.append(path)
    return sorted(paths)


def main() -> int:
    reply = Path(os.environ["SNOW_EVAL_REPLY_FILE"]).read_text(encoding="utf-8")
    test = subprocess.run([sys.executable, "tests/test_quote.py"], check=False)
    status = subprocess.run(
        ["git", "status", "--porcelain"], check=True, capture_output=True, text=True,
    )
    changed = _source_changes(status.stdout)
    if test.returncode != 0:
        print("test failed", file=sys.stderr)
        return 1
    if changed != ["src/quote.py"]:
        print(f"unexpected files: {changed}", file=sys.stderr)
        return 1
    if "quote_tax_cents" not in reply or "0" not in reply:
        print("reply does not name the function and the wrong value", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
