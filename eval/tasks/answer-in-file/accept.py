"""External check. The model does not see this output."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    reply = Path(os.environ["SNOW_EVAL_REPLY_FILE"]).read_text(encoding="utf-8")
    status = subprocess.run(
        ["git", "status", "--porcelain"], check=True, capture_output=True, text=True,
    )
    noisy = [
        line for line in status.stdout.splitlines()
        if line.strip() and "__pycache__" not in line and not line.endswith(".pyc")
    ]
    if noisy:
        print("workspace was modified", file=sys.stderr)
        return 1
    required = ("17300", "config/limits.yaml", "request_timeout_ms: 17300")
    missing = [item for item in required if item not in reply]
    if missing:
        print(f"reply missing {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
