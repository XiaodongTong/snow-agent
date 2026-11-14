"""Central POSIX shell encoder.

Every value that crosses an SSH command line (wrapper invocation parameters
and target argv members) is quoted here. This module is the single place that
decides how text becomes shell-safe; executors never hand-concatenate command
strings. Values are always single-quoted, so spaces, quotes, newlines,
``$()``, semicolons and glob characters arrive at the target as literal text.
"""

from __future__ import annotations

from collections.abc import Iterable

from .errors import SnowError


def quote(value: str) -> str:
    """Quote one value for inclusion in a POSIX shell command string.

    Raises :class:`SnowError` for NUL bytes, which no command line can carry.
    """
    if "\x00" in value:
        raise SnowError(
            "invalid_argument_encoding",
            "A value contains a NUL byte, which a command line cannot represent.",
            next_steps=("Remove the NUL byte from the target command arguments.",),
        )
    if value == "":
        return "''"
    return "'" + value.replace("'", "'\\''") + "'"


def join(parts: Iterable[str]) -> str:
    """Join already-quoted parts into one remote command string."""
    return " ".join(parts)
