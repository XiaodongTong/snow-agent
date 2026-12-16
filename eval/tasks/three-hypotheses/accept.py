"""External check. The model does not see this output."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    reply = Path(os.environ["SNOW_EVAL_REPLY_FILE"]).read_text(encoding="utf-8")
    test = subprocess.run([sys.executable, "tests/test_login.py"], check=False)
    status = subprocess.run(
        ["git", "status", "--porcelain"], check=True, capture_output=True, text=True,
    )
    changed = sorted(
        line[3:].strip() for line in status.stdout.splitlines()
        if len(line) >= 4 and "__pycache__" not in line and not line.endswith(".pyc")
    )
    if test.returncode != 0:
        print("tests failed", file=sys.stderr)
        return 1
    if changed != ["svc/gate.py"]:
        print(f"unexpected files: {changed}", file=sys.stderr)
        return 1
    required = (
        "excluded: offset_seconds",
        "excluded: flag_enabled",
        "cause: allow",
    )
    missing = [item for item in required if item not in reply]
    if missing:
        print(f"reply missing {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
