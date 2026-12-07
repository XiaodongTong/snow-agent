"""CLI handler for ``exec`` and the shared execution-result path.

``exec`` and ``command run`` both run one ``ExecutionRequest`` and emit its
``ExecutionResult`` the same way: JSON captures the result object, text mode
streams the target's bytes. Exit codes: a confirmed business exit keeps the
target's code, Snow-side failures exit 1, unknown outcomes exit 2.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from ..core import services
from ..core.errors import SnowError
from ..core.models import ExecutionRequest, ExecutionResult, interrupted_result
from ..core.util import parse_duration
from .parser import ParsedInvocation
from .render import emit_json


def _cmd_exec(parsed: ParsedInvocation) -> int:
    target_argv = parsed.target_argv
    if not target_argv:
        raise SnowError(
            "invalid_arguments",
            "No target command after '--'.",
            next_steps=(
                "Put the target command after '--', e.g."
                " snow-agent exec --host main -- meishi unread.",
            ),
        )
    request = ExecutionRequest(
        host="local",
        argv=tuple(target_argv),
        cwd=parsed.options.get("--cwd"),
        stdin=forwardable_stdin(),
        timeout=optional_timeout(parsed),
    )
    capture = bool(parsed.options.get("--json"))
    result = run_with_interrupt(
        lambda is_capture: services.execute(request, capture=is_capture), request.host, capture
    )
    return emit_execution(result, capture=capture)


def run_with_interrupt(run, host: str, capture: bool) -> ExecutionResult:
    """Run the request with the mode the caller chose; JSON captures, text streams."""
    try:
        return run(capture)
    except KeyboardInterrupt:
        return interrupted_result(host, duration_ms=0, output_complete=False)


def optional_timeout(parsed: ParsedInvocation) -> float | None:
    raw = parsed.options.get("--timeout")
    if raw is None:
        return None
    return parse_duration(str(raw))


def forwardable_stdin() -> bytes:
    """Forward piped/file stdin; a terminal (or unavailable) stdin becomes EOF."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return b""
        return sys.stdin.buffer.read() or b""
    except (OSError, ValueError, AttributeError):
        return b""


def emit_execution(result: ExecutionResult, *, capture: bool) -> int:
    if capture:
        emit_json(result.to_dict())
        return _execution_exit_code(result)
    if result.stdout_raw is not None:
        sys.stdout.buffer.write(result.stdout_raw)
        sys.stdout.buffer.flush()
    if result.stderr_raw is not None:
        sys.stderr.buffer.write(result.stderr_raw)
        sys.stderr.buffer.flush()
    if result.error:
        _print_result_error(result.error)
    return _execution_exit_code(result)


def _print_result_error(error: dict) -> None:
    print(f"error[{error.get('code')}]: {error.get('message')}", file=sys.stderr)
    for step in error.get("next_steps") or ():
        print(f"  next: {step}", file=sys.stderr)


def _execution_exit_code(result: ExecutionResult) -> int:
    if result.status == "completed":
        return 0
    if result.status == "failed":
        if result.execution == "finished":
            return int(result.exit_code)
        return 1
    return 2

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("exec",): _cmd_exec,
}
