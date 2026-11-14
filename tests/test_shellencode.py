"""Baseline tests for the POSIX shell encoder."""

from __future__ import annotations

import subprocess

import pytest

from snow_agent.core.errors import SnowError
from snow_agent.core.shellencode import join, quote

# Runs a string through real shell parsing the same way the remote side does:
# sh -c receives the wrapper-style script, the quoted value arrives as $1.
_ROUNDTRIP_SCRIPT = "printf '%s\\n' \"$1\""


def _roundtrip(value: str) -> str:
    command = join(["sh", "-c", quote(_ROUNDTRIP_SCRIPT), "snow-check", quote(value)])
    completed = subprocess.run(
        ["/bin/sh", "-c", command], capture_output=True, text=True, check=True
    )
    assert completed.stderr == ""
    return completed.stdout


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plain",
        "with space",
        "single ' quote",
        "line1\nline2",
        "$(echo substituted)",
        "semicolon; separator",
        "glob*char?[x]",
        "中文参数",
        "-dash-start",
        "pipe|amp&gt<",
        "tab\there",
        "'already quoted'",
        "$HOME ${VAR}",
    ],
)
def test_quote_roundtrip_through_shell(value: str) -> None:
    assert _roundtrip(value) == value + "\n"


def test_quote_empty_string_is_explicit() -> None:
    assert quote("") == "''"


def test_quote_rejects_nul() -> None:
    with pytest.raises(SnowError) as excinfo:
        quote("bad\x00value")
    assert excinfo.value.code == "invalid_argument_encoding"


def test_join_concatenates_with_single_spaces() -> None:
    assert join([quote("a"), quote("b c")]) == "'a' 'b c'"
