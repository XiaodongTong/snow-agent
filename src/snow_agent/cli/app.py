"""CLI application: dispatch parsed invocations to core operations.

Dispatch rules: ``--help`` (at any level) and command groups render help;
everything else maps to a core service call. Exit codes: confirmed business
exit keeps the target's code, Snow-side failures exit 1, unknown outcomes
exit 2. In ``--json`` mode stdout carries exactly one result object.
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime, timezone

from .. import __version__
from ..core import help as help_mod
from ..core import services
from ..core.errors import SnowError
from ..core.models import ExecutionRequest, ExecutionResult, interrupted_result
from ..core.util import parse_duration
from .parser import ParsedInvocation, parse_invocation
from .render import (
    emit_json,
    error_envelope,
    render_check_report,
    render_command_line,
    render_error,
    render_host_line,
    success_envelope,
)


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
        return _render_version(parsed)
    if parsed.wants_help or parsed.path == () or parsed.decl.is_group:
        return _render_help_for(parsed.path, parsed.options)
    handler = _HANDLERS.get(parsed.path)
    if handler is None:  # the table and the declaration tree are built together
        raise SnowError(
            "unknown_command",
            f"There is no handler for '{' '.join(parsed.path)}'.",
            next_steps=("Run 'snow-agent --help' to see available commands.",),
        )
    return handler(parsed)


# ---- help ------------------------------------------------------------------


def _render_version(parsed: ParsedInvocation) -> int:
    """One version line in text mode; a version object with --json."""
    if parsed.options.get("--json"):
        emit_json({"schema_version": 1, "kind": "version", "version": __version__})
    else:
        sys.stdout.write(f"snow-agent {__version__}\n")
    return 0


def _render_help_for(path: tuple[str, ...], options: dict[str, str | bool]) -> int:
    fmt = options.get("--format")
    if fmt is not None and fmt not in ("text", "json"):
        raise SnowError(
            "invalid_option_value",
            f"Unknown --format value {fmt!r}; expected 'text' or 'json'.",
            next_steps=("Use --format text or --format json.",),
        )
    json_mode = fmt == "json" or (fmt is None and bool(options.get("--json")))
    if json_mode:
        emit_json(help_mod.capability_json(path))
    else:
        sys.stdout.write(help_mod.render_text(path))
    return 0


def _cmd_help(parsed: ParsedInvocation) -> int:
    words = parsed.arguments.get("PATH") or []
    return _render_help_for(tuple(words), parsed.options)


# ---- configuration ---------------------------------------------------------


def _cmd_init(parsed: ParsedInvocation) -> int:
    result = services.init_config()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    state = "Initialized" if result["created"] else "Already initialized"
    print(f"{state}: {result['config_file']}")
    print("  next: snow-agent host pair http://<target-ip>:<port> main")
    return 0


def _cmd_skill(parsed: ParsedInvocation) -> int:
    agents = parsed.arguments.get("AGENT") or []
    result = services.install_snow_skill(list(agents) if agents else None)
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    installations = result["installations"]
    print(f"Installed snow Skill into {len(installations)} agent(s):")
    for item in installations:
        print(f"  {item['agent']}: {item['path']} ({_skill_status_label(item)})")
    print("  next: snow-agent --help")
    print("  next: snow-agent delegate targets")
    return 0


def _skill_status_label(item: dict) -> str:
    """Status text, with the shared-path marker when other agents use the file."""
    shared = item.get("shared_with") or []
    status = str(item["status"])
    if not shared:
        return status
    return f"{status}; shared with {', '.join(shared)}"


def _cmd_upgrade(parsed: ParsedInvocation) -> int:
    result = services.upgrade_package(check_only=bool(parsed.options.get("--check")))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(_render_upgrade(result))
    return 0


def _render_upgrade(result: dict) -> str:
    version = result["version"]
    latest = result["latest_version"]
    installed = result["installed_version"]
    installer = result["installer"]
    if result["updated"]:
        lines = [
            f"Updated snow-agent {version} -> {installed} ({installer}).",
            f"This process is still {version}; start a new command to use {installed}.",
        ]
        if result.get("daemon_running"):
            lines.append(
                "A running daemon keeps scheduling on the old code until it is"
                " restarted. Workers already running finish the current round"
                " on the old code."
            )
    elif result["update_available"]:
        lines = [f"Update available: snow-agent {version} -> {latest} ({installer})."]
    else:
        lines = [f"snow-agent {version} is up to date."]
    for step in result.get("next_steps") or ():
        lines.append(f"  next: {step}")
    return "\n".join(lines)


# ---- host ------------------------------------------------------------------


def _cmd_host_pair(parsed: ParsedInvocation) -> int:
    address = str(parsed.arguments["ADDRESS"])
    name = str(parsed.arguments["NAME"])
    timeout_s = parse_duration(str(parsed.options.get("--timeout", "10m")))
    info = services.start_pairing(address, name)
    # Diagnostics (the actionable link) go to stderr so --json stdout stays
    # exactly one object and text stdout stays one result block.
    print(f"Pairing with {address!r} as {name!r} (caller ip {info['caller_ip']}).", file=sys.stderr)
    print("Open this link in a browser ON the target device and confirm:", file=sys.stderr)
    print(f"  {info['link']}", file=sys.stderr)
    print(f"Waiting for confirmation (timeout {parsed.options.get('--timeout', '10m')})...",
          file=sys.stderr)
    result = services.await_pairing(address, name, info["pairing_code"], timeout_s=timeout_s)
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    host = result["host"]
    print(f"Paired with '{host['name']}' at {host['address']}"
          f" (whitelisted caller ip: {host.get('paired_ip', info['caller_ip'])}).")
    print(f"  next: snow-agent delegate submit --host {host['name']}"
          " --cwd PATH --agent AGENT --file PLAN.md")
    return 0


def _cmd_host_list(parsed: ParsedInvocation) -> int:
    hosts = services.list_hosts()
    if parsed.options.get("--json"):
        emit_json(success_envelope({"hosts": hosts}))
        return 0
    if not hosts:
        print("No devices registered.")
        print("  next: snow-agent host pair http://<target-ip>:<port> NAME")
        return 0
    print("Registered devices:")
    for host in hosts:
        print(render_host_line(host))
    return 0


def _cmd_host_show(parsed: ParsedInvocation) -> int:
    host = services.show_host(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope({"host": host}))
        return 0
    print(f"name: {host['name']}")
    print(f"transport: {host['transport']}")
    if host["transport"] == "ssh":
        print(f"ssh_destination: {host['ssh_destination']}")
        print("note: SSH transport was removed; re-pair this device to use it.")
    else:
        print(f"address: {host['address']}")
    return 0


def _cmd_host_remove(parsed: ParsedInvocation) -> int:
    result = services.remove_host(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Host '{result['removed']}' removed.")
    return 0


def _cmd_host_paired(parsed: ParsedInvocation) -> int:
    pairings = services.list_paired_devices()
    if parsed.options.get("--json"):
        emit_json(success_envelope({"pairings": pairings}))
        return 0
    if not pairings:
        print("No devices are paired with this machine.")
        print("  next: callers run 'snow-agent host pair <this-address> <name>'")
        return 0
    print("Paired devices (allowed to call this machine):")
    for pairing in pairings:
        print(f"  {pairing['name']}  ip: {pairing['ip']}  paired_at: {pairing['paired_at']}")
    return 0


def _cmd_host_unpair(parsed: ParsedInvocation) -> int:
    result = services.unpair_device(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Pairing '{result['removed']}' removed; its next call is rejected.")
    return 0


# ---- command ---------------------------------------------------------------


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
        stdin=_forwardable_stdin(),
        timeout=_optional_timeout(parsed),
    )
    capture = bool(parsed.options.get("--json"))
    result = _run_with_interrupt(
        lambda is_capture: services.execute(request, capture=is_capture), cmd.host, capture
    )
    return _emit_execution(result, capture=capture)


def _cmd_command_remove(parsed: ParsedInvocation) -> int:
    result = services.remove_command(parsed.arguments["NAME"])
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Command '{result['removed']}' removed.")
    return 0


# ---- delegate -----------------------------------------------------------------


def _cmd_delegate_submit(parsed: ParsedInvocation) -> int:
    result = services.submit_delegation(
        cwd=str(parsed.options["--cwd"]),
        agent=str(parsed.options["--agent"]),
        file=parsed.options.get("--file"),
        task=parsed.options.get("--task"),
        title=parsed.options.get("--title"),
        host=str(parsed.options.get("--host", "local")),
        workflow=parsed.options.get("--workflow"),
        idempotency_key=parsed.options.get("--idempotency-key"),
        provider=parsed.options.get("--provider"),
        model=parsed.options.get("--model"),
        reasoning=parsed.options.get("--reasoning"),
        fast=bool(parsed.options.get("--fast")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Task {result['task_id']} submitted ({result['state']}, queue position"
          f" {result.get('queue_position')}).")
    if result.get("title"):
        print(f"  title: {result['title']}")
    print(f"  project: {result['project']}")
    selection = result.get("model_selection_request")
    if selection:
        parts = []
        if selection.get("provider"):
            parts.append(selection["provider"])
        if selection.get("model"):
            parts.append(selection["model"])
        if selection.get("reasoning"):
            parts.append(f"reasoning={selection['reasoning']}")
        if selection.get("fast"):
            parts.append("fast")
        if parts:
            print(f"  model: {' / '.join(parts)}")
    print(f"  next: snow-agent task show {result['task_id']}")
    return 0


def _cmd_delegate_models(parsed: ParsedInvocation) -> int:
    catalog = services.delegate_models(
        str(parsed.options["--agent"]), host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({"catalog": catalog}))
        return 0
    print(_render_model_catalog(catalog))
    return 0


def _render_model_catalog(catalog: dict) -> str:
    """Layered text view of one agent's normalized model catalog."""
    lines = [f"Model catalog for {catalog['agent']} (source: {catalog['source']}"]
    if catalog.get("source_command"):
        lines[0] += f", via '{catalog['source_command']}'"
    lines[0] += ")"
    account = catalog.get("account")
    if isinstance(account, dict) and account.get("family"):
        acct_bits = [f"family: {account['family']}"]
        if account.get("status"):
            acct_bits.append(f"status: {account['status']}")
        if account.get("coding_plan_connection"):
            acct_bits.append(f"coding_plan: {account['coding_plan_connection']}")
        lines.append(f"account: {', '.join(acct_bits)}")
    for group in catalog.get("providers") or []:
        provider = group.get("provider")
        has_plan_meta = any(group.get(k) for k in ("label", "availability", "source"))
        if has_plan_meta:
            header_parts = []
            if group.get("label"):
                header_parts.append(str(group["label"]))
            if provider:
                header_parts.append(f"({provider})" if header_parts else f"provider {provider}")
            meta = []
            if group.get("source"):
                meta.append(f"source: {group['source']}")
            if group.get("availability"):
                meta.append(f"status: {group['availability']}")
            header = " ".join(header_parts) or "plan"
            if meta:
                header += f"  [{', '.join(meta)}]"
            lines.append(f"{header}:")
        elif provider:
            lines.append(f"provider {provider}:")
        group_models = group.get("models") or []
        for entry in group_models:
            row = f"  {entry['model']}"
            levels = entry.get("reasoning")
            if levels:
                row += f"  reasoning: {'|'.join(levels)}"
                if entry.get("default_reasoning"):
                    row += f" (default {entry['default_reasoning']})"
            elif entry.get("default_reasoning"):
                row += f"  reasoning: {entry['default_reasoning']} (only level)"
            if entry.get("fast"):
                row += "  [fast]"
            lines.append(row)
        if not group_models and has_plan_meta:
            detail = group.get("availability_detail")
            lines.append(f"  (no entitled models — {detail})" if detail else "  (no models)")
            known = group.get("known_models") or []
            if known:
                lines.append(f"  known catalog: {', '.join(str(m) for m in known)}")
    default = catalog.get("default")
    if default:
        bits = []
        if default.get("label"):
            label = str(default["label"])
            bits.append(
                f"{label} ({default['provider']})" if default.get("provider") else label
            )
        elif default.get("provider"):
            bits.append(str(default["provider"]))
        if default.get("model"):
            bits.append(str(default["model"]))
        if default.get("reasoning"):
            bits.append(f"reasoning={default['reasoning']}")
        if bits:
            status = default.get("status")
            avail = default.get("availability")
            if status in ("recommended", "unavailable"):
                suffix = f" [{status}; status: {avail}]" if avail else f" [{status}]"
                lines.append(f"default: {' / '.join(bits)}{suffix}")
            elif status:
                lines.append(f"default: {' / '.join(bits)} [{status}]")
            else:
                lines.append(f"default: {' / '.join(bits)}")
        fallback = default.get("fallback")
        if isinstance(fallback, dict) and fallback.get("model"):
            fb_bits = []
            if fallback.get("label"):
                fb_label = str(fallback["label"])
                fb_bits.append(
                    f"{fb_label} ({fallback['provider']})"
                    if fallback.get("provider")
                    else fb_label
                )
            elif fallback.get("provider"):
                fb_bits.append(str(fallback["provider"]))
            fb_bits.append(str(fallback["model"]))
            if fallback.get("reasoning"):
                fb_bits.append(f"reasoning={fallback['reasoning']}")
            lines.append(f"fallback: {' / '.join(fb_bits)}")
    else:
        lines.append("default: the agent's own current selection (submit without"
                     " the selection options)")
    if catalog.get("fast_supported"):
        lines.append("fast tier: supported (--fast, defaults to false)")
    notes = catalog.get("notes")
    if notes:
        lines.append(f"notes: {notes}")
    return "\n".join(lines)


def _cmd_delegate_targets(parsed: ParsedInvocation) -> int:
    targets = services.delegate_targets(host=str(parsed.options.get("--host", "local")))
    if parsed.options.get("--json"):
        emit_json(success_envelope({"targets": targets}))
        return 0
    if not targets:
        print("No delegation targets are usable on the execution device.")
        print("  next: install and log in a supported agent (codex, opencode,")
        print("  claude-code, antigravity, zcode or cursor).")
        return 0
    print("Delegation targets:")
    for target in targets:
        if target.get("available"):
            note = f" — {target['note']}" if target.get("note") else ""
            print(f"  {target['agent']}  available{note}")
        else:
            print(f"  {target['agent']}  unavailable — {target.get('unavailable_reason')}")
    return 0


# ---- task ---------------------------------------------------------------------


_DISPLAY_PLACEHOLDER = "--"


def _format_task_time(value: str | None) -> str:
    """MM-DD/HH:mm in the running CLI's local time; '--' when unknown.

    Unknown covers not-yet-reached moments and legacy records whose times
    cannot be recovered reliably; unparseable values stay a placeholder too.
    """
    if not value or not isinstance(value, str):
        return _DISPLAY_PLACEHOLDER
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return _DISPLAY_PLACEHOLDER
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # the store records UTC
    return moment.astimezone().strftime("%m-%d/%H:%M")


def _format_task_plan(task: dict) -> str:
    """The persisted plan path string, or the placeholder when there is none."""
    return task.get("source_path") or _DISPLAY_PLACEHOLDER


# ---- task list card rendering ---------------------------------------------------


# Fixed-width left status column: 11 cells for both TTY pills (" completed ")
# and plain-text badges ("[completed]"), keeping the title column straight.
_TASK_BADGE_WIDTH = 11
_TASK_BODY_INDENT = " " * (2 + 2 + 2 + _TASK_BADGE_WIDTH + 2)  # "  01  <11-wide>  "
_TASK_LIST_PLAIN_WIDTH = 74

_STATE_SUMMARY_ORDER = {
    "queue": ("running", "queued", "paused", "blocked", "unknown"),
    "history": ("completed", "cancelled"),
}


def _task_list_palette() -> dict[str, str]:
    """SGR prefixes for the card renderer, empty when colors are off.

    Colors need an interactive stdout and no NO_COLOR override; piped,
    redirected or captured output stays plain text. Pill badges set both
    foreground and background explicitly so contrast holds on dark and
    light terminals alike.
    """
    if not _stdout_is_tty() or os.environ.get("NO_COLOR", "") != "":
        return {}
    return {
        "reset": "\x1b[0m",
        "bold": "\x1b[1m",
        "dim": "\x1b[2m",
        "untitled": "\x1b[2;3m",
        "agent": "\x1b[38;5;146m",
        "pill_running": "\x1b[1;38;5;123;48;5;23m",
        "pill_queued": "\x1b[38;5;153;48;5;24m",
        "pill_completed": "\x1b[38;5;120;48;5;22m",
        "pill_paused": "\x1b[38;5;222;48;5;58m",
        "pill_unknown": "\x1b[38;5;222;48;5;58m",
        "pill_blocked": "\x1b[1;38;5;210;48;5;52m",
        "pill_cancelled": "\x1b[38;5;210;48;5;238m",
        "fg_running": "\x1b[38;5;80m",
        "fg_queued": "\x1b[38;5;75m",
        "fg_completed": "\x1b[38;5;77m",
        "fg_paused": "\x1b[38;5;215m",
        "fg_unknown": "\x1b[38;5;215m",
        "fg_blocked": "\x1b[38;5;203m",
        "fg_cancelled": "\x1b[38;5;203m",
    }


def _paint(palette: dict[str, str], key: str, text: str) -> str:
    """Wrap text in one SGR style; plain passthrough when colors are off."""
    if not palette:
        return text
    return palette[key] + text + palette["reset"]


def _task_list_width(palette: dict[str, str]) -> int:
    """Header rule width: terminal-aware on TTY, deterministic in plain text."""
    if not palette:
        return _TASK_LIST_PLAIN_WIDTH
    columns = shutil.get_terminal_size((_TASK_LIST_PLAIN_WIDTH + 4, 24)).columns
    return max(56, min(columns - 4, 84))


def _task_badge(state: str, palette: dict[str, str]) -> str:
    """Fixed-width left status badge: tinted pill on TTY, [state] in plain text."""
    if not palette:
        return f"[{state}]".ljust(_TASK_BADGE_WIDTH)
    pill_key = f"pill_{state}" if f"pill_{state}" in palette else "pill_unknown"
    return _paint(palette, pill_key, f" {state:^9} ")


def _task_stage_detail(task: dict) -> str | None:
    """Stage for the metadata line, omitting stages that add no information."""
    state = task.get("state") or "unknown"
    stage = task.get("stage") or ""
    if not stage or state == "completed":
        return None
    if state == "queued" and stage == "preflight" and not task.get("started_at"):
        return None
    return stage


def _task_local_moment(value: str | None) -> datetime | None:
    """The local wall-clock moment for a stored UTC timestamp, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # the store records UTC
    return moment.astimezone()


def _format_task_duration(seconds: int) -> str:
    """Monotonic coarse duration: <1m, Nm, Xh or XhYm (no zero minutes)."""
    if seconds < 60:
        return "<1m"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h" if rest == 0 else f"{hours}h{rest}m"


def _task_time_window(task: dict) -> str | None:
    """Compact local-time interval for one card's second line, or None before start."""
    started = _task_local_moment(task.get("started_at"))
    terminal = _task_local_moment(task.get("terminal_at"))
    if started is not None and terminal is not None:
        end = terminal.strftime("%H:%M") if started.date() == terminal.date() else (
            terminal.strftime("%m-%d %H:%M")
        )
        window = f"{started.strftime('%m-%d %H:%M')} → {end}"
        if terminal >= started:
            window += f" ({_format_task_duration(int((terminal - started).total_seconds()))})"
        return window
    if started is not None:
        suffix = "…" if task.get("state") == "running" else "--"
        return f"{started.strftime('%m-%d %H:%M')} → {suffix}"
    if terminal is not None:
        return f"-- → {terminal.strftime('%m-%d %H:%M')}"
    return None


def _task_list_header_lines(
    view: str, tasks: list[dict], palette: dict[str, str]
) -> list[str]:
    """View banner with task count, per-state summary, and a hairline rule."""
    view_label = "HISTORY" if view == "history" else "QUEUE"
    count_word = "task" if len(tasks) == 1 else "tasks"
    count_label = f"{len(tasks)} {count_word}"
    left_plain = f"{view_label} · {count_label}"
    left_styled = (
        f"{_paint(palette, 'bold', view_label)}"
        f"{_paint(palette, 'dim', f' · {count_label}')}"
    )

    counts: dict[str, int] = {}
    for task in tasks:
        state = task.get("state") or "unknown"
        counts[state] = counts.get(state, 0) + 1
    ordered_states = [
        state for state in _STATE_SUMMARY_ORDER.get(view, ()) if state in counts
    ]
    for state in counts:
        if state not in ordered_states:
            ordered_states.append(state)

    summary_plain_parts = [f"{counts[state]} {state}" for state in ordered_states]
    summary_styled_parts = [
        _paint(
            palette,
            f"fg_{state}" if f"fg_{state}" in palette else "fg_unknown",
            f"{counts[state]} {state}",
        )
        for state in ordered_states
    ]
    sep = _paint(palette, "dim", " · ")
    right_plain = " · ".join(summary_plain_parts)
    right_styled = sep.join(summary_styled_parts)

    rule_width = max(_task_list_width(palette), len(left_plain) + 2 + len(right_plain))
    gap = " " * max(2, rule_width - len(left_plain) - len(right_plain))
    return [
        f"  {left_styled}{gap}{right_styled}",
        f"  {_paint(palette, 'dim', '─' * rule_width)}",
    ]


def _task_card_lines(task: dict, position: int, palette: dict[str, str]) -> list[str]:
    """Two-or-three line task block with a left status column and straight title edge.

    Line 1: zero-padded page ordinal, fixed-width status badge, task title.
    Line 2: task id, agent, optional stage/time window/[archived], joined by ' · '.
    Line 3: '↳ PATH' in dim style, only when the task carries a plan path.
    """
    state = task.get("state") or "unknown"
    title = task.get("title")
    title_styled = (
        _paint(palette, "bold", title)
        if title
        else _paint(palette, "untitled", "(no title)")
    )
    head = (
        f"  {_paint(palette, 'dim', f'{position:02d}')}"
        f"  {_task_badge(state, palette)}"
        f"  {title_styled}"
    )

    meta_parts = [
        _paint(palette, "dim", task["task_id"]),
        _paint(palette, "agent", task.get("agent") or _DISPLAY_PLACEHOLDER),
    ]
    stage = _task_stage_detail(task)
    if stage is not None:
        meta_parts.append(_paint(palette, "dim", stage))
    window = _task_time_window(task)
    if window is not None:
        meta_parts.append(_paint(palette, "dim", window))
    if task.get("archived"):
        meta_parts.append(_paint(palette, "dim", "[archived]"))
    sep = _paint(palette, "dim", " · ")
    lines = [head, f"{_TASK_BODY_INDENT}{sep.join(meta_parts)}"]

    source_path = task.get("source_path")
    if source_path:
        lines.append(f"{_TASK_BODY_INDENT}{_paint(palette, 'dim', f'↳ {source_path}')}")
    return lines


def _cmd_task_list(parsed: ParsedInvocation) -> int:
    limit_raw = parsed.options.get("--limit")
    limit = _task_limit_value(limit_raw)
    view = str(parsed.options.get("--type", "queue"))
    result = services.list_delegations(
        host=str(parsed.options.get("--host", "local")),
        cwd=parsed.options.get("--cwd"),
        limit=limit,
        cursor=parsed.options.get("--cursor"),
        view=view,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    tasks = result["tasks"]
    pagination = result.get("pagination") or {}
    if not tasks:
        print("No tasks on this page.")
        print("  next: snow-agent delegate submit --cwd PATH --agent AGENT --file PLAN.md")
        if view == "history":
            print("  next: snow-agent task list for the execution queue")
        else:
            print("  next: snow-agent task list --type history for finished history")
        return 0
    palette = _task_list_palette()
    for line in _task_list_header_lines(view, tasks, palette):
        print(line)
    # Cards separate with one blank line: header rule/card, card/card, card/next.
    for position, task in enumerate(tasks, start=1):
        # The ordinal is display-only: it counts this page's output order and
        # is regenerated on every listing; the task id stays the identity.
        print()
        for line in _task_card_lines(task, position, palette):
            print(line)
    if pagination.get("next_cursor"):
        command = _next_list_command(parsed, pagination["next_cursor"])
        print()
        print(f"  {_paint(palette, 'dim', 'next:')} {command}")
    return 0


def _task_limit_value(raw: str | bool | None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except ValueError as err:
        raise SnowError(
            "invalid_option_value",
            f"The --limit value must be a number between 1 and 20, got {raw!r}.",
            next_steps=("Pick a page size between 1 and 20 tasks.",),
        ) from err


def _next_list_command(parsed: ParsedInvocation, cursor: str) -> str:
    """The full next-page command, keeping this request's filter conditions."""
    words = ["snow-agent", "task", "list", "--cursor", cursor]
    if parsed.options.get("--cwd"):
        words += ["--cwd", str(parsed.options["--cwd"])]
    if parsed.options.get("--host", "local") != "local":
        words += ["--host", str(parsed.options["--host"])]
    if parsed.options.get("--type", "queue") != "queue":
        words += ["--type", str(parsed.options["--type"])]
    return " ".join(words)


def _cmd_task_show(parsed: ParsedInvocation) -> int:
    task = services.show_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({"task": task}))
        return 0
    print(f"task: {task['task_id']}")
    print(f"title: {task.get('title') or '--'}")
    print(f"project: {task['project']}")
    print(f"agent: {task['agent']}  workflow: {task['workflow']}")
    print(f"state: {task['state']}  stage: {task['stage']}")
    print(
        f"start: {_format_task_time(task.get('started_at'))}"
        f"  end: {_format_task_time(task.get('terminal_at'))}"
    )
    print(f"plan: {_format_task_plan(task)}")
    print(f"queue_position: {task.get('queue_position')}")
    if task.get("archived"):
        print(f"archived: true  location: {task.get('archive_path')}")
    retry = task.get("retry")
    if retry and (retry.get("attempts_used") or retry.get("next_attempt_at")):
        print(
            f"retry: attempt {retry.get('attempts_used')} of"
            f" {retry.get('max_attempts')}"
            + (f"  next at {retry['next_attempt_at']}" if retry.get("next_attempt_at") else "")
        )
    if task.get("model_selection_request"):
        selection = task["model_selection_request"]
        bits = []
        if selection.get("provider"):
            bits.append(selection["provider"])
        if selection.get("model"):
            bits.append(selection["model"])
        label = "/".join(bits) or "(agent default)"
        if selection.get("reasoning"):
            label += f" reasoning={selection['reasoning']}"
        if selection.get("fast"):
            label += " fast"
        print(f"model_selection_request: {label}")
    if task.get("model_selection"):
        selection = task["model_selection"]
        plan = selection.get("plan")
        plan_part = f" plan={plan}" if plan else ""
        print(f"model: {selection.get('source_provider')}/{selection.get('model')}"
              f"{plan_part}"
              f" reasoning={selection.get('reasoning')}"
              f" start_plan={selection.get('start_status', 'unknown')}")
    cred = task.get("credential_recovery")
    if cred:
        bits = []
        if cred.get("latest_credential_expires_at"):
            bits.append(f"expires_at={cred['latest_credential_expires_at']}")
        if cred.get("count"):
            bits.append(f"recoveries={cred['count']}")
        if bits:
            print("credential: " + "  ".join(bits))
    if task.get("blocked_by"):
        print(f"blocked_by: {task['blocked_by']}")
    if task.get("session"):
        print(f"session: {task['session']['id']} (view: {task['session']['native_viewer']})")
    if task.get("plan_adjustments"):
        print(f"plan_adjustments: {task['plan_adjustments'].get('file')}"
              f" (no_change: {task['plan_adjustments'].get('no_change')})")
    for run in task.get("validation") or []:
        status = run.get("status", "recorded")
        print(f"validation: {' '.join(run.get('argv') or [])} -> {status}")
    for commit in task.get("preflight_commits") or []:
        print(
            f"preflight_commit: {commit['repo']}  {commit['parent'][:8]} -> {commit['head'][:8]}"
        )
    for commit in task.get("commits") or []:
        if commit.get("no_change"):
            print(f"commit: {commit['repo']}  no change")
        else:
            print(f"commit: {commit['repo']}  {commit['parent'][:8]} -> {commit['head'][:8]}")
    if task.get("error"):
        print(f"error: {task['error'].get('code')}")
    for step in task.get("next_steps") or []:
        print(f"  next: {step}")
    return 0


def _cmd_task_cancel(parsed: ParsedInvocation) -> int:
    result = services.cancel_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("archived"):
        print(f"Archived task {result['task_id']} is {result.get('state')}.")
        return 0
    if result.get("cancelled_now"):
        previous = result.get("previous_state")
        note = f" (previously {previous})" if previous and previous != "queued" else ""
        print(f"Task {result['task_id']} cancelled{note}.")
    else:
        print(f"Cancellation request recorded for task {result['task_id']}.")
        print(f"  {result.get('note', '')}")
    return 0


def _cmd_task_pause(parsed: ParsedInvocation) -> int:
    result = services.pause_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("paused_now"):
        print(f"Task {result['task_id']} paused; it no longer holds its project queue.")
        print(f"  next: snow-agent task resume {result['task_id']}")
    else:
        print(f"Pause request recorded for task {result['task_id']}.")
        print(f"  {result.get('note', '')}")
    return 0


def _cmd_task_delete(parsed: ParsedInvocation) -> int:
    result = services.delete_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("deleted"):
        print(f"Task {result['task_id']} deleted (workspace and git commits kept).")
    else:
        print(f"Task {result['task_id']} was already deleted.")
    return 0


def _cmd_task_resume(parsed: ParsedInvocation) -> int:
    result = services.resume_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Task {result['task_id']} requeued at stage {result.get('stage')}"
          " (queued behind currently waiting tasks).")
    return 0


def _cmd_task_report(parsed: ParsedInvocation) -> int:
    stage = str(parsed.options["--stage"])
    if stage not in ("implemented", "committed"):
        raise SnowError(
            "invalid_stage",
            f"Stage must be implemented or committed, got {stage!r}.",
            next_steps=("Use --stage implemented or --stage committed.",),
        )
    result = services.report_stage(
        parsed.arguments["TASK_ID"], stage, str(parsed.options["--evidence-file"])
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Report accepted: {result.get('stage')} (receipt {result.get('receipt_id')}).")
    return 0


# ---- daemon -------------------------------------------------------------------


def _cmd_daemon_start(parsed: ParsedInvocation) -> int:
    port_raw = parsed.options.get("--port")
    port = _daemon_port_value(port_raw)
    result = services.daemon_start(port)
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("already_running"):
        print(f"Daemon already running (pid {result.get('pid')}).")
        if port is not None and not result.get("listening"):
            print("  It is running without a listener; run 'snow-agent daemon stop'")
            print("  and start it again with --port to serve paired devices.")
    else:
        print(f"Daemon started (pid {result.get('pid')}).")
    if result.get("listening") and result.get("port") is not None:
        print(f"listening on port {result['port']}; usable addresses:")
        for address in result.get("addresses") or []:
            print(f"  {address}")
        print("  callers pair with: snow-agent host pair <address> <name>")
    return 0


def _daemon_port_value(raw: str | bool | None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except ValueError as err:
        raise SnowError(
            "invalid_option_value",
            f"The --port value must be a number between 1 and 65535, got {raw!r}.",
            next_steps=("Pick the port the target device should call, e.g. 8801.",),
        ) from err


def _cmd_daemon_stop(parsed: ParsedInvocation) -> int:
    result = services.daemon_stop()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("was_running"):
        print("Daemon stop requested; active workers finish their rounds.")
    else:
        print("Daemon was not running.")
    return 0


def _cmd_daemon_status(parsed: ParsedInvocation) -> int:
    result = services.daemon_status()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("running"):
        print(f"Daemon running (pid {result['pid']}).")
        if result.get("listening"):
            print(f"listening on port {result['port']}; usable addresses:")
            for address in result.get("addresses") or []:
                print(f"  {address}")
        else:
            print("not listening for paired devices (start with --port to serve).")
    else:
        print("Daemon not running.")
        print("  next: snow-agent daemon start [--port PORT]")
    counts = result.get("tasks") or {}
    print(
        "tasks: "
        + "  ".join(f"{state}={counts.get(state, 0)}" for state in counts)
    )
    for active in result.get("active") or []:
        print(f"  active: {active['task_id']} stage={active['stage']}"
              f" worker_pid={active.get('worker_pid')}")
    return 0


# ---- built-in agent -----------------------------------------------------------


def _cmd_agent_providers(parsed: ParsedInvocation) -> int:
    result = services.agent_list_providers(
        filter_query=parsed.options.get("--filter"),
        refresh=bool(parsed.options.get("--refresh")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    providers = result["providers"]
    if not providers:
        print("No matching providers found.")
        return 0
    print(f"Catalog providers ({result['count']}):")
    for item in providers:
        env_note = f"  env: {item['env_var']}" if item.get("env_var") else ""
        print(
            f"  {item['id']}  {item['name']}"
            f"  protocol: {item['protocol']}  base_url: {item['api_base']}{env_note}"
        )
    print("  next: snow-agent agent setup --provider ID --api-key-stdin")
    return 0


def _cmd_agent_setup(parsed: ParsedInvocation) -> int:
    key_file = parsed.options.get("--api-key-file")
    wants_stdin = bool(parsed.options.get("--api-key-stdin"))
    if wants_stdin and key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )
    stdin_key = _read_secret_stdin() if (wants_stdin or key_file is None) else None
    result = services.agent_setup_provider(
        provider_id=str(parsed.options["--provider"]),
        base_url=parsed.options.get("--base-url"),
        protocol=parsed.options.get("--protocol"),
        name=parsed.options.get("--name"),
        default_model=parsed.options.get("--default-model"),
        config_path=parsed.options.get("--config"),
        api_key_stdin=stdin_key,
        api_key_file=str(key_file) if key_file is not None else None,
        dry_run=bool(parsed.options.get("--dry-run")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    provider = result["provider"]
    models = result["models"]
    if result["saved"]:
        print(
            f"Saved provider '{provider['id']}' ({len(models)} models,"
            f" source: {result['source']}) to {result['config_path']}."
        )
        print(f"  default_model: {result['default_model']}")
    else:
        print(
            f"Discovered {len(models)} models for provider '{provider['id']}'"
            f" (source: {result['source']}, dry-run):"
        )
    for model in models:
        marker = "  · thinking" if model["reasoning"] else ""
        default_tag = (
            "  [default]" if model["selection_id"] == result["default_model"] else ""
        )
        print(f"  {model['selection_id']}{marker}{default_tag}")
    print("  next: snow-agent agent models")
    return 0


def _cmd_agent_models(parsed: ParsedInvocation) -> int:
    result = services.agent_list_models(parsed.options.get("--config"))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Model configs ({result['config_path']}):")
    for model in result["models"]:
        marker = "  [default]" if model["default"] else ""
        print(
            f"  {model['id']}  provider: {model['provider']}"
            f"  protocol: {model['protocol']}  model: {model['model']}{marker}"
        )
    return 0


def _cmd_agent_chat(parsed: ParsedInvocation) -> int:
    if parsed.options.get("--json") or parsed.options.get("--no-input") or not _stdout_is_tty():
        raise SnowError(
            "agent_chat_not_interactive",
            "'agent chat' opens an interactive TUI and needs an interactive terminal.",
            next_steps=(
                "Run 'snow-agent agent run --task TEXT [--json]' for"
                " non-interactive one-shot tasks.",
            ),
        )
    return services.agent_chat_launch(
        config_path=parsed.options.get("--config"),
        model_id=parsed.options.get("--model"),
        cwd=parsed.options.get("--cwd"),
    )


def _cmd_agent_run(parsed: ParsedInvocation) -> int:
    result = services.agent_run_task(
        task=str(parsed.options["--task"]),
        config_path=parsed.options.get("--config"),
        model_id=parsed.options.get("--model"),
        cwd=parsed.options.get("--cwd"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(result["reply"])
    if result["files"]:
        print("files:")
        for path in result["files"]:
            print(f"  {path}")
    else:
        print("no files created")
    return 0


# ---- exec ------------------------------------------------------------------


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
        stdin=_forwardable_stdin(),
        timeout=_optional_timeout(parsed),
    )
    capture = bool(parsed.options.get("--json"))
    result = _run_with_interrupt(
        lambda is_capture: services.execute(request, capture=is_capture), request.host, capture
    )
    return _emit_execution(result, capture=capture)


# ---- shared helpers --------------------------------------------------------


def _run_with_interrupt(run, host: str, capture: bool) -> ExecutionResult:
    """Run the request with the mode the caller chose; JSON captures, text streams."""
    try:
        return run(capture)
    except KeyboardInterrupt:
        return interrupted_result(host, duration_ms=0, output_complete=False)


def _optional_timeout(parsed: ParsedInvocation) -> float | None:
    raw = parsed.options.get("--timeout")
    if raw is None:
        return None
    return parse_duration(str(raw))


def _forwardable_stdin() -> bytes:
    """Forward piped/file stdin; a terminal (or unavailable) stdin becomes EOF."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return b""
        return sys.stdin.buffer.read() or b""
    except (OSError, ValueError, AttributeError):
        return b""


def _read_secret_stdin() -> str | None:
    """Read a piped secret from stdin; returns ``None`` when stdin is a TTY or unavailable."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read()
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw).decode("utf-8")
        text = sys.stdin.read()
        return text if isinstance(text, str) else None
    except (OSError, ValueError, AttributeError, UnicodeDecodeError):
        return None


def _stdout_is_tty() -> bool:
    """Whether stdout is an interactive terminal; unavailable stdout is not."""
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def _emit_execution(result: ExecutionResult, *, capture: bool) -> int:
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


_HANDLERS = {
    ("help",): _cmd_help,
    ("init",): _cmd_init,
    ("skill",): _cmd_skill,
    ("upgrade",): _cmd_upgrade,
    ("host", "pair"): _cmd_host_pair,
    ("host", "list"): _cmd_host_list,
    ("host", "show"): _cmd_host_show,
    ("host", "remove"): _cmd_host_remove,
    ("host", "paired"): _cmd_host_paired,
    ("host", "unpair"): _cmd_host_unpair,
    ("command", "add"): _cmd_command_add,
    ("command", "list"): _cmd_command_list,
    ("command", "show"): _cmd_command_show,
    ("command", "check"): _cmd_command_check,
    ("command", "run"): _cmd_command_run,
    ("command", "remove"): _cmd_command_remove,
    ("exec",): _cmd_exec,
    ("delegate", "submit"): _cmd_delegate_submit,
    ("delegate", "targets"): _cmd_delegate_targets,
    ("delegate", "models"): _cmd_delegate_models,
    ("task", "list"): _cmd_task_list,
    ("task", "show"): _cmd_task_show,
    ("task", "cancel"): _cmd_task_cancel,
    ("task", "pause"): _cmd_task_pause,
    ("task", "delete"): _cmd_task_delete,
    ("task", "resume"): _cmd_task_resume,
    ("task", "report"): _cmd_task_report,
    ("daemon", "start"): _cmd_daemon_start,
    ("daemon", "stop"): _cmd_daemon_stop,
    ("daemon", "status"): _cmd_daemon_status,
    ("agent", "providers"): _cmd_agent_providers,
    ("agent", "setup"): _cmd_agent_setup,
    ("agent", "models"): _cmd_agent_models,
    ("agent", "chat"): _cmd_agent_chat,
    ("agent", "run"): _cmd_agent_run,
}
