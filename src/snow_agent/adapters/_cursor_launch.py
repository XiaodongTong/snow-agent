"""Retry a rejected Grok Build task folder within the same worker process group."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from threading import Thread

_TAIL_BYTES = 8192
_FOLDER_ERRORS = (
    b"already one of the session's folders",
    b"every folder of the session sits directly",
    b"not trusted; run grok there with",
)


def _drain_stderr(stream, tail: bytearray) -> None:
    for block in iter(lambda: stream.read1(_TAIL_BYTES), b""):
        tail.extend(block)
        del tail[:-_TAIL_BYTES]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # The supervisor is the process-group leader recorded by the worker.
    # Its child inherits that group, and exec preserves the leader on retry.
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        stderr = bytearray()
        reader = Thread(target=_drain_stderr, args=(proc.stderr, stderr))
        reader.start()
        started = False
        stdout_tail = bytearray()
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                stdout_tail.extend(line[-_TAIL_BYTES:])
                del stdout_tail[:-_TAIL_BYTES]
                continue
            kind = event.get("type") if isinstance(event, dict) else None
            if isinstance(kind, str) and kind:
                started = True
                if kind in {"system", "result"}:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
        exit_code = proc.wait()
        reader.join()

    if exit_code > 0 and not started and any(
        b"Couldn't create session: Invalid params:" in output
        and any(marker in output for marker in _FOLDER_ERRORS)
        for output in (stderr, stdout_tail)
    ):
        # --add-dir and its value are immediately before the positional prompt.
        os.execv(argv[0], [*argv[:-3], argv[-1]])
    if stderr or stdout_tail:
        print("Native CLI produced diagnostics.", file=sys.stderr)
    return 128 - exit_code if exit_code < 0 else exit_code


if __name__ == "__main__":
    raise SystemExit(main())
