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


def stdout_is_tty() -> bool:
    """Whether stdout is an interactive terminal; unavailable stdout is not."""
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def render_host_line(host: dict[str, Any]) -> str:
    if host.get("transport") == "ssh":
        return (
            f"  {host['name']}  {host['transport']}  {host.get('ssh_destination', '')}"
            "  (removed transport; re-pair required)"
        )
    return f"  {host['name']}  {host['transport']}  {host.get('address', '')}"


def render_command_line(cmd: dict[str, Any]) -> str:
    cwd = cmd.get("cwd")
    suffix = f"  cwd: {cwd}" if cwd else ""
    return f"  {cmd['name']}  host: {cmd['host']}  bin: {cmd['bin']}{suffix}"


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


def render_model_catalog(catalog: dict[str, Any]) -> str:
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
            if entry.get("policy") == "deny":
                row += "  [denied]"
            elif entry.get("policy") == "explicit":
                row += "  [explicit]"
            if entry.get("usable") is False:
                row += "  [quota exhausted]"
            lines.append(row)
        if not group_models and has_plan_meta:
            detail = group.get("availability_detail")
            lines.append(f"  (no entitled models — {detail})" if detail else "  (no models)")
            known = group.get("known_models") or []
            if known:
                lines.append(f"  candidates: {', '.join(str(m) for m in known)}")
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
        lines.append(
            "default: the agent's own current selection (submit without"
            " the selection options)"
        )
    if catalog.get("fast_supported"):
        lines.append("fast tier: supported (--fast, defaults to false)")
    notes = catalog.get("notes")
    if notes:
        lines.append(f"notes: {notes}")
    return "\n".join(lines)
