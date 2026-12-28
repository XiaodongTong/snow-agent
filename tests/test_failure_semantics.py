"""Acceptance tests for failure semantics and no-replay.

The result must distinguish "confirmed finished" from "nobody knows": unknown
outcomes never carry an inferred exit code, timeouts and user interrupts
report their cause, and a timed-out execution is never silently replayed.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path

from snow_agent.core.local_exec import LocalExecutor
from snow_agent.core.models import ExecutionRequest


def sh(script: str) -> list[str]:
    if os.name != "nt":
        return ["/bin/sh", "-c", script]
    if script.endswith("& wait"):
        return [sys.executable, "-c", (
            "import subprocess, sys; "
            "subprocess.run([sys.executable, '-c', 'import time; time.sleep(10)'])"
        )]
    return [sys.executable, "-c", "import time; time.sleep(5)"]


def run(argv: list[str], **kwargs):
    return LocalExecutor().execute(ExecutionRequest(argv=tuple(argv), **kwargs))


def test_total_timeout_is_unknown_with_timeout_reason() -> None:
    # On POSIX, proc.kill() leaves the grandchild holding the pipes open, so
    # output completeness cannot be claimed. On Windows, the Job Object kills
    # the entire tree, allowing drain to reach a clean EOF.
    result = run(sh("sleep 5 & wait"), timeout=0.5)
    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.transport_exit_code is None
    assert result.error["code"] == "timeout"
    assert result.output_complete is (os.name == "nt")


def test_user_interrupt_is_unknown_with_interrupt_reason() -> None:
    def send_sigint() -> None:
        # Comfortably above the process spawn chain under load, so the signal
        # lands while the executor is blocked in communicate().
        time.sleep(1.0)
        if os.name == "nt":
            import _thread
            _thread.interrupt_main()
        else:
            os.kill(os.getpid(), signal.SIGINT)

    killer = threading.Thread(target=send_sigint, daemon=True)
    killer.start()
    result = run(sh("sleep 10 & wait"))
    killer.join()

    assert (result.status, result.execution) == ("unknown", "unknown")
    assert result.exit_code is None
    assert result.error["code"] == "interrupted"
    assert result.output_complete is (os.name == "nt")


def test_timed_out_execution_is_never_replayed(tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    script = (
        f"printf 'run\\n' >> {counter}; sleep 5"
    )
    argv = sh(script) if os.name != "nt" else [
        sys.executable, "-c", "import pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).open('a').write('run\\n'); time.sleep(5)", str(counter)
    ]
    result = run(argv, timeout=1.0)
    assert result.status == "unknown"
    # The target ran exactly once; the executor never replays a request whose
    # outcome is unconfirmed.
    assert counter.read_text().splitlines().count("run") == 1
    assert result.exit_code is None


def test_timeout_next_steps_do_not_prescribe_a_rerun() -> None:
    result = run(sh("sleep 5"), timeout=0.4)
    steps = " ".join(result.error["next_steps"]).lower()
    assert "check" in steps or "verify" in steps
    assert "re-run" not in steps
    assert "repeat" in steps and "never replays" in steps
