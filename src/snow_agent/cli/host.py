"""CLI handlers for the ``host`` command family: pairing and registered devices."""

from __future__ import annotations

import sys
from collections.abc import Callable

from ..core import services
from ..core.util import parse_duration
from .parser import ParsedInvocation
from .render import emit_json, render_host_line, success_envelope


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

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("host", "pair"): _cmd_host_pair,
    ("host", "list"): _cmd_host_list,
    ("host", "show"): _cmd_host_show,
    ("host", "remove"): _cmd_host_remove,
    ("host", "paired"): _cmd_host_paired,
    ("host", "unpair"): _cmd_host_unpair,
}
