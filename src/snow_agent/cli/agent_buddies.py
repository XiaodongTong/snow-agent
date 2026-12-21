"""Render and dispatch Buddy management operations."""

from collections.abc import Callable
from typing import Any

from ..core import services
from ..core.agent_buddies import ALLOWED_TOOLS
from ..core.errors import SnowError
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _model(buddy: dict[str, Any]) -> str:
    """The model a Buddy answers with, with its thinking level when it has one."""
    model = buddy["model"] or "current chat model"
    return f"{model} · {buddy['thinking']}" if buddy.get("thinking") else model


def _render(parsed: ParsedInvocation, result: dict[str, Any]) -> int:
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
    elif "removed" in result:
        print(f"Removed Buddy {result['removed']}.")
    elif "buddy" in result and "source" in result["buddy"]:
        buddy = result["buddy"]
        print(f"{buddy['name']} ({buddy['source']}) · {_model(buddy)}")
        print(f"Follow replies: {buddy['on_main_reply']}")
        print(f"Tools: {', '.join(buddy['tools']) or 'none'}")
        print(f"Activation prompt: {buddy['activation_prompt']}")
        print(f"Prompt: {buddy['prompt']}")
    elif "buddy" in result:
        buddy = result["buddy"]
        print(f"Saved Buddy {buddy['name']} ({_model(buddy)}).")
    else:
        print(f"Buddies ({result['config_path']}):")
        for buddy in result["buddies"]:
            status = "follows replies" if buddy["on_main_reply"] else "manual"
            print(f"  {buddy['name']} · {_model(buddy)} · {status} · tools: {', '.join(buddy['tools']) or 'none'}")
    return 0


def _tools(parsed: ParsedInvocation) -> tuple[str, ...] | None:
    raw = parsed.options.get("--tools")
    if raw is None:
        return None
    result = tuple(dict.fromkeys(part.strip() for part in str(raw).split(",") if part.strip()))
    if not result or any(tool not in ALLOWED_TOOLS for tool in result):
        raise SnowError("invalid_arguments", "Buddy tools must be a comma-separated subset of Glob,Grep,Read,WebFetch,WebSearch,Bash,Write,Edit.")
    return result


def _action(action: str, parsed: ParsedInvocation) -> int:
    options = parsed.options
    follow = None
    if options.get("--follow-main-replies") and options.get("--no-follow-main-replies"):
        raise SnowError("invalid_arguments", "Choose only one follow-main-replies option.")
    if options.get("--follow-main-replies"):
        follow = True
    if options.get("--no-follow-main-replies"):
        follow = False
    values: dict[str, Any] = {"name": parsed.arguments.get("NAME")}
    if action in {"add", "update"}:
        values.update(model=options.get("--model"), color=options.get("--color"),
                      tools=_tools(parsed), on_main_reply=follow, prompt=options.get("--prompt"),
                      activation_prompt=options.get("--activation-prompt"))
    return _render(parsed, services.agent_buddies(action, **values))


def _list(parsed: ParsedInvocation) -> int:
    return _render(parsed, services.agent_buddies("list"))


def _show(parsed: ParsedInvocation) -> int:
    return _action("show", parsed)


def _add(parsed: ParsedInvocation) -> int:
    return _action("add", parsed)


def _update(parsed: ParsedInvocation) -> int:
    return _action("update", parsed)


def _remove(parsed: ParsedInvocation) -> int:
    return _action("remove", parsed)


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("agent", "buddies", "list"): _list,
    ("agent", "buddies", "show"): _show,
    ("agent", "buddies", "add"): _add,
    ("agent", "buddies", "update"): _update,
    ("agent", "buddies", "remove"): _remove,
}
