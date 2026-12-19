"""Shell integration service: the snippet behind ``snow shell-init``."""

from __future__ import annotations

from ..shell_init import SHELL_SNIPPET


def shell_init_script() -> str:
    """The zsh/bash snippet loaded by ``eval "$(snow shell-init)"``."""
    return SHELL_SNIPPET
