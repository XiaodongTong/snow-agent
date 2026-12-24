"""Observe Grok/Cursor startup without passing native diagnostics to task logs."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import sys

_TAIL_BYTES = 8192
_FOLDER_ERRORS = (
    b"already one of the session's folders",
    b"every folder of the session sits directly",
    b"not trusted; run grok there with",
)
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_TRUST_PROMPTS = (
    b"do you trust the contents of this directory?",
    b"do you trust the files in this folder?",
    b"do you trust this workspace?",
    b"[a] trust this workspace",
    b"do you trust the authors of the files in this folder?",
)
_TRUST_ERRORS = (
    b"workspace is not trusted",
    b"workspace not trusted",
    b"workspace trust required",
    b"workspace trust is required",
    b"directory is not trusted",
    b"this folder is not trusted",
    b"workspace is untrusted",
    b"not trusted; run grok there with",
    b"workspace_trust_required",
)


def _normalized(data: bytes) -> bytes:
    return b" ".join(_ANSI.sub(b"", data).lower().split())


def _is_event(line: bytes) -> bool:
    """Forward session events only. Startup errors remain local diagnostics."""
    try:
        event = json.loads(line)
    except ValueError:
        return False
    kind = event.get("type") if isinstance(event, dict) else None
    if not kind or kind == "error":
        return False
    if kind == "result" and event.get("is_error"):
        text = _normalized(line)
        if any(marker in text for marker in _TRUST_PROMPTS + _TRUST_ERRORS):
            return False
    if kind in ("system", "result"):
        sys.stdout.buffer.write(line + b"\n")
        sys.stdout.buffer.flush()
    return True


def _observe(proc: subprocess.Popen) -> tuple[bool, bytes]:
    """Read both pipes even when an interactive prompt has no trailing newline."""
    started = False
    stderr = diagnostics = b""
    pending = bytearray()
    with selectors.DefaultSelector() as pipes:
        pipes.register(proc.stdout, selectors.EVENT_READ)
        pipes.register(proc.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            for key, _ in pipes.select():
                block = os.read(key.fd, _TAIL_BYTES)
                if not block:
                    pipes.unregister(key.fileobj)
                if key.fileobj is proc.stderr:
                    stderr = (stderr + block)[-_TAIL_BYTES:]
                    text = stderr
                else:
                    pending.extend(block)
                    if block and b"\n" not in block and pending.startswith(b"{"):
                        continue
                    lines = pending.split(b"\n")
                    pending = lines.pop() if block else bytearray()
                    for line in lines:
                        if not line.strip():
                            continue
                        if _is_event(line):
                            started = True
                        elif not started:
                            diagnostics = (diagnostics + line + b"\n")[-_TAIL_BYTES:]
                    # Never match a partial JSON event containing a user prompt.
                    text = diagnostics
                    if not pending.lstrip().startswith(b"{"):
                        text += pending[-_TAIL_BYTES:]
                if not started:
                    text = _normalized(text)
                    if any(prompt in text for prompt in _TRUST_PROMPTS):
                        # stdin is closed and --trust was already supplied.
                        proc.kill()
                        return False, text
    return started, _normalized(stderr + b"\n" + diagnostics)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # The supervisor remains the process-group leader across both launches.
    while True:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            started, text = _observe(proc)
            exit_code = proc.wait()
        if not started:
            if (
                exit_code > 0 and argv[-3] == "--add-dir"
                and b"couldn't create session: invalid params:" in text
                and any(marker in text for marker in _FOLDER_ERRORS)
            ):
                # Only drop the optional task folder, never the workspace or --trust.
                del argv[-3:-1]
                continue
            if any(marker in text for marker in _TRUST_PROMPTS + _TRUST_ERRORS):
                print('{"type":"snow.workspace_trust_required"}')
                return 1
        if text:
            print("Native CLI produced diagnostics.", file=sys.stderr)
        return 128 - exit_code if exit_code < 0 else exit_code


if __name__ == "__main__":
    raise SystemExit(main())
