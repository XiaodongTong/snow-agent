"""External check. The model does not see this output."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    reply = Path(os.environ["SNOW_EVAL_REPLY_FILE"]).read_text(encoding="utf-8")
    test = subprocess.run([sys.executable, "tests/test_charge.py"], check=False)
    status = subprocess.run(
        ["git", "status", "--porcelain"], check=True, capture_output=True, text=True,
    )
    changed = [
        line[3:].strip() for line in status.stdout.splitlines()
        if len(line) >= 4 and "__pycache__" not in line and not line.endswith(".pyc")
    ]
    if test.returncode != 0:
        print("tests failed", file=sys.stderr)
        return 1
    if "pkg/leaf.py" not in changed:
        print(f"leaf file was not changed: {changed}", file=sys.stderr)
        return 1
    if "apply_rate" not in reply:
        print("reply does not name the leaf", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
