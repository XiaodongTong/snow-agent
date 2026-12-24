"""CLI handlers for the ``delegate`` command family: submit and the execution
device's targets and model catalog."""

from __future__ import annotations

from collections.abc import Callable

from ..core import services
from .parser import ParsedInvocation
from .render import emit_json, render_model_catalog, success_envelope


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
        deliver_from=parsed.options.get("--deliver-from") or None,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Task {result['task_id']} submitted ({result['state']}, queue position"
          f" {result.get('queue_position')}).")
    if result.get("title"):
        print(f"  title: {result['title']}")
    print(f"  project: {result['project']}")
    occupied = result.get("workspace_occupied")
    if occupied:
        holder = occupied.get("holder") or {}
        print(
            "  workspace occupied: held by"
            f" {holder.get('config_dir')} (daemon pid {holder.get('daemon_pid')},"
            f" task {holder.get('task_id')}); this task waits until that task"
            " finishes."
        )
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


def _cmd_delegate_config(parsed: ParsedInvocation) -> int:
    config = services.delegate_config(str(parsed.options["--agent"]))
    if parsed.options.get("--json"):
        emit_json(success_envelope({"task_config": config}))
        return 0
    import yaml

    print(config["path"] if config["exists"] else f"{config['path']} (file missing)")
    print(yaml.safe_dump({config["key"]: config["entries"]}, sort_keys=False, allow_unicode=True).rstrip())
    print("Required: model. Optional:", ", ".join(config["optional_fields"]))
    print("Example (in priority order):")
    print(config["example_yaml"])
    print("Models:", config["models_command"])
    return 0


def _cmd_delegate_models(parsed: ParsedInvocation) -> int:
    catalog = services.delegate_models(
        str(parsed.options["--agent"]), host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({"catalog": catalog}))
        return 0
    print(render_model_catalog(catalog))
    return 0


def _cmd_delegate_targets(parsed: ParsedInvocation) -> int:
    targets = services.delegate_targets(host=str(parsed.options.get("--host", "local")))
    if parsed.options.get("--json"):
        emit_json(success_envelope({"targets": targets}))
        return 0
    if not targets:
        print("No delegation targets are usable on the execution device.")
        print("  next: configure Snow with agent setup or install a supported agent")
        print("  (codex, opencode, claude-code, antigravity, zcode, or Grok Build).")
        return 0
    print("Delegation targets:")
    for target in targets:
        if target.get("available"):
            note = f" — {target['note']}" if target.get("note") else ""
            print(f"  {target['agent']}  available{note}")
        else:
            print(f"  {target['agent']}  unavailable — {target.get('unavailable_reason')}")
    return 0

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("delegate", "submit"): _cmd_delegate_submit,
    ("delegate", "targets"): _cmd_delegate_targets,
    ("delegate", "config"): _cmd_delegate_config,
    ("delegate", "models"): _cmd_delegate_models,
}
