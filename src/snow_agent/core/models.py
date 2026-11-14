"""Execution request/result contracts shared by every executor and frontend.

Local and remote execution both accept :class:`ExecutionRequest` and return
:class:`ExecutionResult`; callers (CLI, Command, future Job/Task/TUI) never
touch transport details.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field

from .errors import SnowError

RESULT_SCHEMA_VERSION = 1
DEFAULT_OUTPUT_LIMIT = 1_048_576  # per-stream JSON capture cap, in bytes


@dataclass
class ExecutionRequest:
    """One execution: host alias (``local`` or registered), argv, optional cwd/stdin/timeout."""

    host: str
    argv: tuple[str, ...]
    cwd: str | None = None
    stdin: bytes | None = None
    timeout: float | None = None


@dataclass
class ExecutionResult:
    """Unified result of one execution attempt.

    ``status`` is ``completed`` / ``failed`` / ``unknown``; ``execution`` is
    ``not_started`` / ``finished`` / ``unknown``. ``exit_code`` is only set
    when a valid target exit was confirmed. ``*_raw`` carries unencoded bytes
    for text-mode frontends and is never part of the JSON payload.
    """

    host: str
    status: str
    execution: str
    exit_code: int | None
    transport_exit_code: int | None
    stdout: str
    stderr: str
    output_complete: bool
    duration_ms: int
    error: dict[str, object] | None = None
    stdout_encoding: str = "utf-8"
    stderr_encoding: str = "utf-8"
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    schema_version: int = RESULT_SCHEMA_VERSION
    stdout_raw: bytes | None = field(default=None, repr=False, compare=False)
    stderr_raw: bytes | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "host": self.host,
            "status": self.status,
            "execution": self.execution,
            "exit_code": self.exit_code,
            "transport_exit_code": self.transport_exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_encoding": self.stdout_encoding,
            "stderr_encoding": self.stderr_encoding,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "output_complete": self.output_complete,
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


def validate_target_argv(argv: Sequence[str]) -> None:
    """Reject an empty target command and arguments a command line cannot carry."""
    if not argv:
        raise SnowError(
            "invalid_arguments",
            "The target command is empty.",
            next_steps=(
                "Provide at least the program name after '--', e.g. snow-agent exec -- git status.",
            ),
        )
    for part in argv:
        if "\x00" in part:
            raise SnowError(
                "invalid_argument_encoding",
                "A target argument contains a NUL byte, which a command line cannot represent.",
                next_steps=("Remove the NUL byte from the target command arguments.",),
            )


def decode_stream(raw: bytes, limit: int = DEFAULT_OUTPUT_LIMIT) -> tuple[str, str, bool]:
    """Decode captured bytes for JSON results.

    Returns ``(text, encoding, truncated)``. Non-UTF-8 output is returned as
    Base64 with an encoding marker instead of silently corrupted bytes. The
    limit only shapes the captured value; callers keep draining the pipe.
    """
    truncated = len(raw) > limit
    taken = raw[:limit] if truncated else raw
    try:
        return taken.decode("utf-8"), "utf-8", truncated
    except UnicodeDecodeError:
        pass
    if truncated:
        # The cut may split a multibyte character; back off to a boundary.
        for back in range(1, 4):
            try:
                return taken[:-back].decode("utf-8"), "utf-8", truncated
            except UnicodeDecodeError:
                continue
    return base64.b64encode(taken).decode("ascii"), "base64", truncated


@dataclass(frozen=True)
class CapturedStream:
    """One captured output stream, carrying text and its raw bytes.

    Unknown, timeout and interrupted results keep whatever output was already
    captured, so callers never lose partial business output when the transport
    dies; ``output_complete`` marks that more output may have existed.
    """

    text: str = ""
    encoding: str = "utf-8"
    truncated: bool = False
    raw: bytes | None = None

    @classmethod
    def decoded(cls, raw: bytes | None, limit: int = DEFAULT_OUTPUT_LIMIT) -> CapturedStream:
        """Decode captured bytes; ``None`` (streamed live) becomes an empty capture."""
        if raw is None:
            return cls()
        text, encoding, truncated = decode_stream(raw, limit)
        return cls(text=text, encoding=encoding, truncated=truncated, raw=raw)


def result_from_error(
    host: str,
    err: SnowError,
    *,
    execution: str = "not_started",
    duration_ms: int = 0,
    output_complete: bool = True,
    transport_exit_code: int | None = None,
    stdout: CapturedStream | None = None,
    stderr: CapturedStream | None = None,
) -> ExecutionResult:
    """Build a result for a Snow-side failure; no business exit code is inferred."""
    status = "failed" if execution != "unknown" else "unknown"
    out = stdout or CapturedStream()
    err_stream = stderr or CapturedStream()
    return ExecutionResult(
        host=host,
        status=status,
        execution=execution,
        exit_code=None,
        transport_exit_code=transport_exit_code,
        stdout=out.text,
        stderr=err_stream.text,
        output_complete=output_complete,
        duration_ms=duration_ms,
        error=err.to_dict(),
        stdout_encoding=out.encoding,
        stderr_encoding=err_stream.encoding,
        stdout_truncated=out.truncated,
        stderr_truncated=err_stream.truncated,
        stdout_raw=out.raw,
        stderr_raw=err_stream.raw,
    )


def timeout_result(
    host: str,
    duration_ms: int,
    output_complete: bool,
    *,
    stdout: CapturedStream | None = None,
    stderr: CapturedStream | None = None,
) -> ExecutionResult:
    """Result for a total timeout: the target never confirmed an exit."""
    err = SnowError(
        "timeout",
        "The command exceeded the total timeout; the local wait was stopped"
        " and the outcome is unknown.",
        next_steps=(
            "Check on the execution host whether the operation is still running"
            " or already finished.",
            "Only repeat the command if repeating it is safe; snow-agent never replays it.",
        ),
    )
    return result_from_error(
        host,
        err,
        execution="unknown",
        duration_ms=duration_ms,
        output_complete=output_complete,
        stdout=stdout,
        stderr=stderr,
    )


def interrupted_result(
    host: str,
    duration_ms: int,
    output_complete: bool,
    *,
    stdout: CapturedStream | None = None,
    stderr: CapturedStream | None = None,
) -> ExecutionResult:
    """Result for a user interruption without target exit confirmation."""
    err = SnowError(
        "interrupted",
        "The execution was interrupted before the target reported an exit; the outcome is unknown.",
        next_steps=("Check on the execution host whether the operation is still running.",),
    )
    return result_from_error(
        host,
        err,
        execution="unknown",
        duration_ms=duration_ms,
        output_complete=output_complete,
        stdout=stdout,
        stderr=stderr,
    )
