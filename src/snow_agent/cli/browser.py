"""CLI handlers for the ``browser`` command family."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from ..core import services
from ..core.browser_sessions import DEFAULT_SESSION_NAME, parse_wait_duration
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _str_opt(parsed: ParsedInvocation, key: str) -> str | None:
    value = parsed.options.get(key)
    return str(value) if isinstance(value, str) else None


def _cmd_browser_setup(parsed: ParsedInvocation) -> int:
    result = services.browser_setup(
        install_node=not bool(parsed.options.get("--no-install-node")),
        install_browser=bool(parsed.options.get("--install-browser")),
        force=bool(parsed.options.get("--force")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    _render_setup_text(result)
    return 0


def _render_setup_text(result: dict[str, Any]) -> None:
    node = result["node"]
    cli = result["playwright_cli"]
    browsers = result.get("system_browsers") or []
    print(f"node: {node['source']} {node.get('version') or '-'} ({node.get('path') or '-'})")
    print(
        f"playwright-cli: {cli['source']} {cli.get('version') or '-'}"
        f" ({cli.get('path') or '-'})"
    )
    if browsers:
        names = ", ".join(f"{b['name']} [{b['channel']}]" for b in browsers)
        print(f"system browsers: {names}")
    else:
        print("system browsers: none detected")
    print(
        f"config: {result['config_path']}"
        f" (channel: {result.get('preferred_channel') or 'bundled chromium'})"
    )
    if result.get("browser_installed"):
        print("bundled browser: installed (chromium)")
    if result.get("actions"):
        print("actions: " + ", ".join(result["actions"]))


def _cmd_browser_status(parsed: ParsedInvocation) -> int:
    result = services.browser_status()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    _render_status_text(result)
    return 0


def _render_status_text(result: dict[str, Any]) -> None:
    node = result["node"]
    cli = result["playwright_cli"]
    browsers = result.get("system_browsers") or []
    cfg = result.get("config") or {}
    probe = result.get("live_probe") or {}
    sessions = result.get("sessions") or []

    ready_text = "ready" if result.get("ready") else "setup required"
    print(f"browser runtime: {ready_text}")
    node_req = "ok" if node.get("meets_requirement") else "needs >= 20"
    print(
        f"  node: {node['source']} {node.get('version') or '-'} [{node_req}]"
        + (f" ({node['path']})" if node.get("path") else "")
    )
    print(
        f"  playwright-cli: {cli['source']} {cli.get('version') or '-'}"
        + (f" ({cli['path']})" if cli.get("path") else "")
    )
    if browsers:
        names = ", ".join(f"{b['name']} ({b['channel']})" for b in browsers)
        print(f"  system browsers: {names}")
    else:
        print("  system browsers: none detected")
    cfg_state = "exists" if cfg.get("exists") else "missing"
    channel = cfg.get("preferred_channel") or "default"
    print(f"  config: {cfg.get('path')} [{cfg_state}, channel={channel}]")

    attachable = probe.get("attachable") or []
    needs_enable = probe.get("needs_enable") or []
    if attachable:
        targets = ", ".join(f"{t['channel']} ({t['mode']})" for t in attachable)
        print(f"  attachable browsers: {targets}")
    elif needs_enable:
        channels = ", ".join(item.get("channel", "chrome") for item in needs_enable)
        print(
            f"  attachable browsers: none ready ({channels} detected;"
            " enable chrome://inspect/#remote-debugging)"
        )
    elif probe.get("probed"):
        print("  attachable browsers: none detected")
    else:
        print(f"  attachable browsers: not probed ({probe.get('error') or 'unavailable'})")

    print(f"  sessions ({len(sessions)}): {result.get('sessions_dir')}")
    for sess in sessions:
        attached = "attached" if sess.get("attached") else "isolated"
        print(
            f"    {sess['name']}: {attached} ({sess.get('mode') or '-'})"
            f" artifacts={sess.get('artifact_count', 0)}"
        )


def _cmd_browser_connect(parsed: ParsedInvocation) -> int:
    mode = _str_opt(parsed, "--mode") or "auto"
    wait_s = parse_wait_duration(_str_opt(parsed, "--wait"), default=60.0)
    session = _str_opt(parsed, "--session") or DEFAULT_SESSION_NAME
    as_json = bool(parsed.options.get("--json"))

    def on_waiting(info: dict[str, Any]) -> None:
        print(
            f"Waiting up to {info['wait_s']:g}s for an attachable browser"
            f" (mode: {info['mode']})...",
            file=sys.stderr,
        )
        for step in info.get("instructions") or []:
            print(f"  {step}", file=sys.stderr)

    result = services.browser_connect(
        mode=mode,
        wait_s=wait_s,
        session=session,
        on_waiting=None if as_json else on_waiting,
    )
    if as_json:
        emit_json(success_envelope(result))
        return 0
    print(
        f"Connected to {result['channel']} via {result['mode']}"
        f" (session: {result['session']})."
    )
    print(f"  session dir: {result['session_dir']}")
    return 0


def _cmd_browser_run(parsed: ParsedInvocation) -> int:
    session = _str_opt(parsed, "--session") or DEFAULT_SESSION_NAME
    attach = _str_opt(parsed, "--attach") or "auto"
    isolated = bool(parsed.options.get("--isolated"))

    pos_args = parsed.arguments.get("ARGS")
    leading = list(pos_args) if isinstance(pos_args, list) else []
    pw_args = [*leading, *parsed.target_argv]

    result = services.browser_run(
        pw_args,
        session=session,
        attach=attach,
        isolated=isolated,
    )
    exit_code = int(result["exit_code"])
    if parsed.options.get("--json"):
        payload = {"schema_version": 1, "ok": exit_code == 0, **result}
        emit_json(payload)
        return exit_code

    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    if stdout:
        sys.stdout.write(stdout)
        if not stdout.endswith("\n"):
            sys.stdout.write("\n")
    if stderr:
        sys.stderr.write(stderr)
        if not stderr.endswith("\n"):
            sys.stderr.write("\n")
    print(
        f"[browser] mode={result['mode']} session={result['session']}"
        f" dir={result['session_dir']}"
    )
    artifacts = result.get("artifacts") or []
    if artifacts:
        print("[browser] artifacts:")
        for artifact in artifacts:
            print(f"  {artifact}")
    return exit_code


def _cmd_browser_clean(parsed: ParsedInvocation) -> int:
    session = _str_opt(parsed, "--session")
    clean_all = bool(parsed.options.get("--all"))
    result = services.browser_clean(session=session, clean_all=clean_all)
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    removed = result.get("removed") or []
    if removed:
        print(f"Removed {len(removed)} browser session(s): {', '.join(removed)}")
    else:
        print("No browser session artifact directories to remove.")
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("browser", "setup"): _cmd_browser_setup,
    ("browser", "status"): _cmd_browser_status,
    ("browser", "connect"): _cmd_browser_connect,
    ("browser", "run"): _cmd_browser_run,
    ("browser", "clean"): _cmd_browser_clean,
}
