"""CLI handlers for the ops commands: ``config path/show`` and ``doctor``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core import config_inspect, doctor
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _cmd_config_path(parsed: ParsedInvocation) -> int:
    result = config_inspect.inspect_paths()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"config dir: {result['config_dir']}  ({result['config_dir_source']})")
    for label, info in result["paths"].items():
        if label == "config_dir":
            continue
        state = "exists" if info["exists"] else "missing"
        mode = f" mode {info['mode']}" if info.get("mode") else ""
        size = info.get("size_bytes")
        size_text = f" {size}B" if size else ""
        print(f"  {label}: {info['path']} [{state}{mode}{size_text}]")
    return 0


_SECTION_ORDER = ("hosts", "commands", "models", "search", "jobs", "daemon")


def _cmd_config_show(parsed: ParsedInvocation) -> int:
    section = parsed.options.get("--section") or "all"
    result = config_inspect.inspect_config(
        section=config_inspect.validate_section(section),
        models_config_path=parsed.options.get("--config"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    _render_config_text(result)
    return 0


def _render_config_text(result: dict[str, Any]) -> None:
    runtime = result["runtime"]
    print(f"version: {runtime['version']} (dev runtime)" if runtime["dev_runtime"]
          else f"version: {runtime['version']}")
    print(f"config dir: {runtime['config_dir']}  ({runtime['config_dir_source']})")
    if result.get("env"):
        print("env:")
        for key, item in result["env"].items():
            state = "set" if item["set"] else "default"
            print(f"  {key}: {item['value']}  [{state}]")
    if result.get("paths"):
        print("paths:")
        for label, info in result["paths"].items():
            state = "exists" if info["exists"] else "missing"
            print(f"  {label}: {info['path']} [{state}]")
    effective = result.get("effective") or {}
    for name in _SECTION_ORDER:
        if name not in effective:
            continue
        renderer = _SECTION_RENDERERS[name]
        print(f"{name}:")
        for line in renderer(effective[name]):
            print(f"  {line}")


def _render_hosts(section: dict[str, Any]) -> list[str]:
    status = section["status"]
    lines = [f"status: {status}"]
    if status == "invalid":
        error = section.get("error") or {}
        lines.append(f"error: {error.get('code')} - {error.get('message')}")
        return lines
    lines.append(f"count: {section['count']}")
    lines.append(f"legacy ssh records: {section['legacy_ssh_count']}")
    for item in section.get("items") or []:
        lines.append(f"host {item['name']}: {item['transport']} {item['address'] or '-'}")
    for pairing in section.get("pairings") or []:
        lines.append(
            f"pairing {pairing['name']}: ip {pairing['ip']} paired {pairing['paired_at']}"
        )
    return lines


def _render_commands(section: dict[str, Any]) -> list[str]:
    lines = [f"status: {section['status']}"]
    if section["status"] == "invalid":
        error = section.get("error") or {}
        lines.append(f"error: {error.get('code')} - {error.get('message')}")
        return lines
    lines.append(f"count: {section['count']}")
    for item in section.get("items") or []:
        lines.append(f"command {item['name']}: host {item['host']} bin {item['bin']}")
    return lines


def _render_models(section: dict[str, Any]) -> list[str]:
    lines = [f"status: {section['status']}", f"config: {section['config_path']}"]
    if section["status"] != "ok":
        error = section.get("error") or {}
        if error:
            lines.append(f"error: {error.get('code')} - {error.get('message')}")
        return lines
    lines.append(f"default model: {section['default_model'] or '-'}")
    lines.append(f"model count: {section['model_count']}")
    for provider in section.get("providers") or []:
        key_state = "configured" if provider["key_configured"] else "missing"
        lines.append(
            f"provider {provider['id']}: {provider['protocol']} {provider['base_url']}"
            f" key={key_state} ({provider['key_source']}) models={provider['model_count']}"
        )
        if provider["header_names"]:
            lines.append(f"  custom headers: {', '.join(provider['header_names'])}")
    return lines


def _render_search(section: dict[str, Any]) -> list[str]:
    lines = [f"status: {section['status']}", f"config: {section['config_path']}"]
    if section["status"] == "invalid":
        error = section.get("error") or {}
        lines.append(f"error: {error.get('code')} - {error.get('message')}")
        return lines
    lines.append(f"default provider: {section['default_provider'] or '-'}")
    for provider in section.get("providers") or []:
        state = "configured" if provider.get("configured") else "not configured"
        default = " default" if provider.get("default") else ""
        lines.append(f"provider {provider['id']}: {state}{default}")
    if section.get("unrecognized"):
        lines.append(f"unrecognized ids: {', '.join(section['unrecognized'])}")
    return lines


def _render_jobs(section: dict[str, Any]) -> list[str]:
    return [
        f"status: {section['status']}",
        f"db: {section.get('db_path', '-')}",
        f"total: {section.get('total', 0)}",
        f"enabled: {section.get('enabled', 0)}",
    ]


def _render_daemon(section: dict[str, Any]) -> list[str]:
    lines = [
        f"running: {'yes' if section['running'] else 'no'}",
        f"pid: {section['pid'] or '-'}",
        f"listening: {'yes' if section['listening'] else 'no'}"
        + (f" (port {section['port']})" if section.get("port") else ""),
    ]
    if section.get("stale_pid_file"):
        lines.append("note: stale daemon.pid present")
    return lines


_SECTION_RENDERERS = {
    "hosts": _render_hosts,
    "commands": _render_commands,
    "models": _render_models,
    "search": _render_search,
    "jobs": _render_jobs,
    "daemon": _render_daemon,
}


# ---- doctor -----------------------------------------------------------------


_STATUS_MARKS = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]", "skip": "[SKIP]"}


def _cmd_doctor(parsed: ParsedInvocation) -> int:
    only = parsed.options.get("--only")
    timeout_raw = parsed.options.get("--timeout")
    result = doctor.run_doctor(
        only=only,
        network=bool(parsed.options.get("--network")),
        config_path=parsed.options.get("--config"),
        timeout_s=doctor.parse_probe_timeout(timeout_raw),
    )
    if parsed.options.get("--json"):
        # The diagnostic object is the result itself (it already carries
        # schema_version / ok / status per its contract).
        emit_json(result)
    else:
        _render_doctor_text(result)
    summary = result["summary"]
    if summary["fail"] or (parsed.options.get("--strict") and summary["warn"]):
        return 1
    return 0


def _render_doctor_text(result: dict[str, Any]) -> None:
    print(f"doctor ({result['mode']}, {result['duration_ms']}ms): {result['status']}")
    for category in result["categories"]:
        print(f"{category['id']} - {category['title']}: {category['status']}")
        for check in category["checks"]:
            mark = _STATUS_MARKS.get(check["status"], "[?]")
            print(f"  {mark} {check['id']}: {check['summary']}")
            for step in check["next_steps"]:
                print(f"      next: {step}")
    summary = result["summary"]
    print(
        f"summary: pass {summary['pass']} · warn {summary['warn']}"
        f" · fail {summary['fail']} · skip {summary['skip']}"
    )
    for step in result["next_steps"]:
        print(f"next: {step}")


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ('config', 'path'): _cmd_config_path,
    ('config', 'show'): _cmd_config_show,
    ('doctor',): _cmd_doctor,
}
