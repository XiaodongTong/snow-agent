"""CLI handlers for the ``command`` command family: reusable local CLI entries."""

from __future__ import annotations

from collections.abc import Callable

from ..core import services
from ..core.models import ExecutionRequest
from .exec import (
    emit_execution,
    forwardable_stdin,
    optional_timeout,
    run_with_interrupt,
)
from .parser import ParsedInvocation
from .render import emit_json, render_check_report, render_command_line, success_envelope


def _cmd_command_add(parsed: ParsedInvocation) -> int:
    cmd = services.add_command(
        parsed.arguments["NAME"],
        parsed.options.get("--host", "local"),
        parsed.options["--bin"],
        parsed.options.get("--cwd"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({"command": cmd}))
        return 0
    print(f"Command '{cmd['name']}' added (host: {cmd['host']}, bin: {cmd['bin']}).")
    print(f"  next: snow-agent command check {cmd['name']}")
    return 0


def _cmd_command_list(parsed: ParsedInvocation) -> int:
    commands = services.list_commands()
    if parsed.options.get("--json"):
        emit_json(success_envelope({"commands": commands}))
        return 0
    if not commands:
        print("No commands registered.")
        print("  next: snow-agent command add NAME --host HOST --bin EXECUTABLE")
        return 0
    print("Registered commands:")
    for cmd in commands:
        print(render_command_line(cmd))
    return 0


def _cmd_command_show(parsed: ParsedInvocation) -> int:
    cmd = services.show_command(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope({"command": cmd}))
        return 0
    print(f"name: {cmd['name']}")
    print(f"host: {cmd['host']}")
    print(f"bin: {cmd['bin']}")
    print(f"cwd: {cmd['cwd'] if cmd['cwd'] is not None else '(target default)'}")
    return 0


def _cmd_command_check(parsed: ParsedInvocation) -> int:
    report = services.check_command(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(report)
    else:
        print(render_check_report(report))
    if report["result"] == "pass":
        return 0
    return 2 if report["result"] == "unknown" else 1


def _cmd_command_run(parsed: ParsedInvocation) -> int:
    cmd = services.resolve_command(parsed.arguments["NAME"])
    request = ExecutionRequest(
        host=cmd.host,
        argv=(cmd.bin, *parsed.target_argv),
        cwd=cmd.cwd,
        stdin=forwardable_stdin(),
        timeout=optional_timeout(parsed),
    )
    capture = bool(parsed.options.get("--json"))
    result = run_with_interrupt(
        lambda is_capture: services.execute(request, capture=is_capture), cmd.host, capture
    )
    return emit_execution(result, capture=capture)


def _cmd_command_remove(parsed: ParsedInvocation) -> int:
    result = services.remove_command(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Command '{result['removed']}' removed.")
    return 0

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("command", "add"): _cmd_command_add,
    ("command", "list"): _cmd_command_list,
    ("command", "show"): _cmd_command_show,
    ("command", "check"): _cmd_command_check,
    ("command", "run"): _cmd_command_run,
    ("command", "remove"): _cmd_command_remove,
}
