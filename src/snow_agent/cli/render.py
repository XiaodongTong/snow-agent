"""Rendering helpers: JSON envelopes, text results and error output.

stdout carries business data (or exactly one JSON object); stderr carries
diagnostics.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from ..core.errors import SnowError


def emit_json(payload: dict[str, Any]) -> None:
    """Print one machine-readable object to stdout."""
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def success_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": 1, "ok": True, **payload}


def error_envelope(err: SnowError) -> dict[str, Any]:
    return {"schema_version": 1, "ok": False, "error": err.to_dict()}


def render_error(err: SnowError) -> None:
    """Print a human-readable error with next steps to stderr."""
    print(f"error[{err.code}]: {err.message}", file=sys.stderr)
    for step in err.next_steps:
        print(f"  next: {step}", file=sys.stderr)
    if err.details:
        print(f"  details: {json.dumps(err.details, ensure_ascii=False)}", file=sys.stderr)


def render_host_line(host: dict[str, Any]) -> str:
    return f"  {host['name']}  {host['transport']}  {host['ssh_destination']}"


def render_command_line(cmd: dict[str, Any]) -> str:
    cwd = cmd.get("cwd")
    suffix = f"  cwd: {cwd}" if cwd else ""
    return f"  {cmd['name']}  host: {cmd['host']}  bin: {cmd['bin']}{suffix}"




def render_test_report(report: dict[str, Any]) -> str:
    lines = [f"host '{report['host']}' test results:"]
    for check in report["checks"]:
        suffix = f" — {check['detail']}" if check.get("detail") else ""
        lines.append(f"  {check['name']}: {check['result']}{suffix}")
    lines.append(f"status: {report['status']}")
    for step in report.get("next_steps") or []:
        lines.append(f"  next: {step}")
    return "\n".join(lines)


def render_check_report(report: dict[str, Any]) -> str:
    lines = [f"command '{report['command']}' check result: {report['result']}"]
    if report.get("resolved_path"):
        lines.append(f"  resolved: {report['resolved_path']}")
    error = report.get("error")
    if error:
        lines.append(f"  error[{error.get('code')}]: {error.get('message')}")
    for step in report.get("next_steps") or []:
        lines.append(f"  next: {step}")
    return "\n".join(lines)
