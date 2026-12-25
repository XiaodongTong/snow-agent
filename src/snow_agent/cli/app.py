"""CLI application: dispatch parsed invocations to the command families.

Dispatch rules: ``--help`` (at any level) and command groups render help;
everything else maps to a handler of the command's family, which calls the
core services and renders the result. Exit codes: confirmed business exit
keeps the target's code, Snow-side failures exit 1, unknown outcomes exit 2.
In ``--json`` mode stdout carries exactly one result object.

One module owns one command family, handlers and ``HANDLERS`` table alike
(``general``, ``host``, ``command``, ``exec``, ``delegate``, ``task``, ``daemon``,
``agent`` and its ``agent_*`` siblings, ``job``, ``ops``). This module only
merges those tables and dispatches: a new subcommand is added inside its
family module and never here.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from ..core.errors import SnowError
from . import (
    agent,
    agent_buddies,
    agent_rules,
    agent_search,
    agent_sessions,
    agent_worktrees,
    browser,
    command,
    daemon,
    delegate,
    general,
    host,
    job,
    ops,
    task,
)
from . import exec as execute
from .general import render_help_for, render_version
from .parser import ParsedInvocation, parse_invocation
from .render import emit_json, error_envelope, render_error

#: The command family modules, in CLI order; each exports a ``HANDLERS`` table.
_FAMILIES = (
    general,
    host,
    command,
    execute,
    delegate,
    task,
    daemon,
    agent,
    agent_buddies,
    agent_rules,
    agent_search,
    agent_sessions,
    agent_worktrees,
    browser,
    job,
    ops,
)

#: Command path -> handler, merged from the family tables.
HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    path: handler for family in _FAMILIES for path, handler in family.HANDLERS.items()
}


def run_cli(argv: list[str]) -> int:
    """Console entry point for argument invocations. Returns the process exit code."""
    args = list(argv)
    json_requested = _argv_requests_json(args)
    try:
        parsed = parse_invocation(args)
        return _dispatch(parsed)
    except SnowError as err:
        if json_requested:
            emit_json(error_envelope(err))
        else:
            render_error(err)
        return 1
    except KeyboardInterrupt:
        print("error[interrupted]: interrupted before completion.", file=sys.stderr)
        return 2


def _argv_requests_json(args: list[str]) -> bool:
    for token in args:
        if token == "--":
            return False
        if token == "--json":
            return True
    return False


def _dispatch(parsed: ParsedInvocation) -> int:
    if parsed.options.get("--version"):
        return render_version(parsed)
    if parsed.wants_help or parsed.path == () or parsed.decl.is_group:
        return render_help_for(parsed.path, parsed.options)
    handler = HANDLERS.get(parsed.path)
    if handler is None:  # the tables and the declaration tree are built together
        raise SnowError(
            "unknown_command",
            f"There is no handler for '{' '.join(parsed.path)}'.",
            next_steps=("Run 'snow-agent --help' to see available commands.",),
        )
    return handler(parsed)
