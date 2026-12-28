"""Run pytest with one wall-clock budget for the entire selection."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

TEST_SECONDS = 295
INTERRUPT_SECONDS = 3
KILL_SECONDS = 1


def stop_pytest(process: subprocess.Popen[bytes]) -> None:
    # Give pytest workers a chance to run their fixture teardown first.
    with suppress(OSError):
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(process.pid, signal.SIGINT)
    try:
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=INTERRUPT_SECONDS)
    finally:
        if os.name == "nt":
            if process.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   timeout=KILL_SECONDS, capture_output=True)
        else:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=KILL_SECONDS)


def main(args: list[str]) -> int:
    deadline = time.monotonic() + TEST_SECONDS
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    process = subprocess.Popen([sys.executable, "-m", "pytest", *args], **options)
    try:
        returncode = process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        print(f"Test run exceeded {TEST_SECONDS}s. Stopping pytest.", file=sys.stderr, flush=True)
        stop_pytest(process)
        return 124
    except KeyboardInterrupt:
        stop_pytest(process)
        return 130
    return returncode if returncode >= 0 else 128 - returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
