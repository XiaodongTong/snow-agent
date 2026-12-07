"""Whether the local Task Daemon is alive, read from its pid file.

``runtime.daemon.DaemonControl`` writes ``daemon.pid`` under the task store's
base directory. A caller that only needs the liveness answer — the task
transport before a local dispatch, the upgrade notice about a daemon still on
old code — reads it here, so core never imports the runtime to ask whether
the daemon runs. The identity check (pid plus process start time) rejects a
pid that was reused by another process.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .util import process_alive

PID_FILENAME = "daemon.pid"


def read_pid_file(base_dir: Path) -> dict[str, Any] | None:
    """The parsed pid file, or ``None`` when absent, unreadable or malformed."""
    path = base_dir / PID_FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def running_pid(base_dir: Path) -> int | None:
    """The pid of the live daemon recorded under ``base_dir``, or ``None``."""
    data = read_pid_file(base_dir)
    if data is None:
        return None
    pid = data.get("pid")
    if not isinstance(pid, int):
        return None
    if not process_alive(pid, data.get("started_at")):
        return None
    return pid
