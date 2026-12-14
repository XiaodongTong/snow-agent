"""Render the offline chat rule service results."""

from collections.abc import Callable
from typing import Any

from ..core import services
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _render(parsed: ParsedInvocation, result: dict[str, Any]) -> int:
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
    elif "removed" in result:
        print(f"Removed chat rule {result['removed']}.")
    elif "rule" in result:
        rule = result["rule"]
        print(f"Saved chat rule {rule['id']} [{rule['path'] or 'global'}].")
    else:
        print(f"Chat rules ({result['config_path']}):")
        for rule in result["rules"]:
            print(f"{rule['id']} [{rule['path'] or 'global'}] {rule['prompt']}")
        if not result["rules"]:
            print("No matching rules. Add one with 'snow-agent agent rules add --prompt TEXT'.")
    return 0


def _list(parsed: ParsedInvocation) -> int:
    return _render(parsed, services.agent_rules_list(cwd=parsed.options.get("--cwd")))


def _add(parsed: ParsedInvocation) -> int:
    return _render(
        parsed,
        services.agent_rules_add(
            prompt=str(parsed.options["--prompt"]), path=parsed.options.get("--path")
        ),
    )


def _update(parsed: ParsedInvocation) -> int:
    return _render(
        parsed,
        services.agent_rules_update(
            str(parsed.arguments["ID"]),
            prompt=parsed.options.get("--prompt"),
            path=parsed.options.get("--path"),
            global_scope=bool(parsed.options.get("--global")),
        ),
    )


def _remove(parsed: ParsedInvocation) -> int:
    return _render(parsed, services.agent_rules_remove(str(parsed.arguments["ID"])))


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("agent", "rules", "list"): _list,
    ("agent", "rules", "add"): _add,
    ("agent", "rules", "update"): _update,
    ("agent", "rules", "remove"): _remove,
}
