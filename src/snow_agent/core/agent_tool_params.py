"""Tool-name and argument normalisation for the built-in agent's tools.

Models carry habits over from other agents: a lowercase tool name, ``cmd``
for ``command``, a file named with ``path`` instead of ``file_path``, a number
sent as a string, an optional parameter sent as ``null``.
:func:`canonical_tool_name` maps a tool name onto the declared spelling before
anything consumes it, so the history, the turn events and the tools all see
one name. :func:`canonical_arguments` maps one call's arguments onto the names
and types the schema declares and returns a sentence for every change it
applied, which the tool result repeats to the model. It never raises: a value
it cannot interpret is left for
:func:`~snow_agent.core.agent_tool_schemas.validate_params` to report.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from .agent_shell import MAX_BASH_TIMEOUT_SECONDS
from .agent_tool_schemas import HISTORY_SCHEMAS, SCHEMA_BY_NAME
from .model_messages import (
    AssistantDone,
    NeutralMessage,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
)

#: Every tool the built-in agent can expose; a name that differs from one of
#: them only by letter case is that tool.
BUILTIN_TOOLS = (
    "Glob",
    "Grep",
    "Read",
    "Write",
    "Edit",
    "Bash",
    "TaskStop",
    "WebFetch",
    "WebSearch",
    *HISTORY_SCHEMAS,
    "Subagent",
    "Skill",
    "SkillCreate",
    "Snow",
    "AskUserQuestion",
    "SubmitPlan",
)

#: Other agents' names for a tool of this agent.
TOOL_ALIASES = {"bash": "Bash", "sh": "Bash", "shell": "Bash"}

#: Parameter names models use by habit, by tool: ``{sent: declared}``. A name
#: whose meaning is inverted or depends on another parameter is resolved in
#: :func:`_grep_flags` instead.
PARAM_ALIASES: dict[str, dict[str, str]] = {
    "Glob": {},
    "HistorySearch": {"search": "query", "max_results": "limit"},
    "HistoryRead": {"index": "message_index", "messageIndex": "message_index"},
    "Grep": {
        "query": "pattern",
        "search": "pattern",
        "include": "glob",
        "include_pattern": "glob",
        "glob_pattern": "glob",
        "file_pattern": "glob",
        "type": "glob",
        "-i": "ignore_case",
        "i": "ignore_case",
        "case_insensitive": "ignore_case",
        "insensitive": "ignore_case",
        "fixed_strings": "literal",
    },
    "Read": {
        "path": "file_path",
        "filePath": "file_path",
        "filename": "file_path",
        "file": "file_path",
        "start_line": "offset",
        "from_line": "offset",
        "line_count": "limit",
        "max_lines": "limit",
        "num_lines": "limit",
    },
    "Write": {
        "path": "file_path",
        "filePath": "file_path",
        "filename": "file_path",
        "file": "file_path",
    },
    "Edit": {
        "path": "file_path",
        "filePath": "file_path",
        "filename": "file_path",
        "file": "file_path",
        "oldString": "old_string",
        "oldText": "old_string",
        "old_text": "old_string",
        "old_str": "old_string",
        "newString": "new_string",
        "newText": "new_string",
        "new_text": "new_string",
        "new_str": "new_string",
        "replaceAll": "replace_all",
        "replace_all_occurrences": "replace_all",
        "all": "replace_all",
    },
    "Bash": {
        "cmd": "command",
        "script": "command",
        "cwd": "workdir",
        "working_directory": "workdir",
        "dir_path": "workdir",
        "run_in_background": "background",
        "is_background": "background",
        "bg": "background",
    },
}


def canonical_tool_name(name: object) -> Any:
    """The declared spelling of ``name``; anything else comes back unchanged."""
    if not isinstance(name, str):
        return name
    if name in BUILTIN_TOOLS:
        return name
    alias = TOOL_ALIASES.get(name)
    if alias is not None:
        return alias
    lowered = name.lower()
    return next((tool for tool in BUILTIN_TOOLS if tool.lower() == lowered), name)


def canonical_event(event: Any) -> Any:
    """One adapter stream event with its tool names in the declared spelling."""
    if isinstance(event, AssistantDone):
        message = event.message
        if not isinstance(message, NeutralMessage):
            return event
        parts = tuple(
            replace(part, name=canonical_tool_name(part.name))
            if isinstance(part, ToolCallPart)
            else part
            for part in message.parts
        )
        return replace(event, message=replace(message, parts=parts))
    if isinstance(event, ToolCall):
        return replace(event, name=canonical_tool_name(event.name))
    if isinstance(event, ToolCallInvalid):
        return replace(event, name=canonical_tool_name(event.name))
    return event


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _coerce(value: Any, spec: dict[str, Any]) -> Any:
    """The value as the schema's type, or ``value`` itself when it cannot be read."""
    kind = spec.get("type")
    if kind == "integer":
        if isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError:
                return value
        elif type(value) is int:
            return value
        elif _is_number(value):
            number = float(value)
        else:
            return value
        return int(number) if math.isfinite(number) and number.is_integer() else value
    if kind == "boolean" and isinstance(value, str):
        text = value.strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
    allowed = spec.get("enum")
    if allowed and isinstance(value, str):
        return next(
            (
                option
                for option in allowed
                if isinstance(option, str) and option.lower() == value.strip().lower()
            ),
            value,
        )
    return value


def _changed(name: str, sent: Any, applied: Any) -> str:
    return (
        f"Parameter {name!r} was sent as {json.dumps(sent)} and applied as {json.dumps(applied)}."
    )


def _grep_flags(raw: Mapping[str, Any], notes: list[str]) -> dict[str, Any]:
    """Rewrite the Grep flags whose meaning depends on another parameter.

    ``caseSensitive: false`` is "ignore case" (the hyphen-led ``-i`` of other
    agents is a plain alias); ``regex: false`` is a literal
    search; ``files_only: true`` selects the files-only output; ``-n`` changes
    nothing because a match always carries its line number. Grep's earlier
    shape (``query`` for the search text, ``pattern`` for the file filter)
    keeps its meaning as well.
    """
    params = dict(raw)
    if "query" in params and "pattern" in params:
        if "glob" not in params:
            params["glob"] = params["pattern"]
        params["pattern"] = params["query"]
        del params["query"]
        notes.append("Parameters 'query' and 'pattern' were applied as 'pattern' and 'glob'.")
    regex = params.pop("regex", None)
    if isinstance(regex, bool) and "literal" not in params:
        params["literal"] = not regex
        notes.append(_changed("literal", {"regex": regex}, not regex))
    for key in ("caseSensitive", "case_sensitive"):
        value = params.pop(key, None)
        if isinstance(value, bool) and "ignore_case" not in params:
            params["ignore_case"] = not value
            notes.append(_changed("ignore_case", {key: value}, not value))
    for key in ("files_only", "filesOnly", "names_only"):
        value = params.pop(key, None)
        if value and "output_mode" not in params:
            params["output_mode"] = "files_with_matches"
            notes.append(_changed("output_mode", {key: value}, "files_with_matches"))
    params.pop("-n", None)
    return params


def _read_window(params: dict[str, Any], notes: list[str]) -> None:
    """Turn an inclusive ``end_line`` into a line count."""
    end = params.pop("end_line", None)
    start = params.get("offset", 1)
    if not _is_number(end) or not isinstance(start, int) or isinstance(start, bool):
        return
    if end >= start and "limit" not in params:
        params["limit"] = int(end) - start + 1
        notes.append(_changed("limit", {"offset": start, "end_line": end}, params["limit"]))


def _bash_timeout(params: dict[str, Any], notes: list[str]) -> None:
    """Cap modest overruns in seconds and accept millisecond-style timeouts."""
    millis = params.pop("timeout_ms", None)
    if _is_number(millis) and "timeout" not in params:
        params["timeout"] = max(1, round(millis / 1000))
        notes.append(_changed("timeout", {"timeout_ms": millis}, params["timeout"]))
        # The unit was explicit. Validate the resulting seconds without guessing again.
        return
    timeout = params.get("timeout")
    if (
        isinstance(timeout, int)
        and not isinstance(timeout, bool)
        and timeout > MAX_BASH_TIMEOUT_SECONDS
    ):
        # Only infer milliseconds for waits of at least 10,000 ms. A request
        # for e.g. 900 seconds should still get the full foreground wait.
        if timeout < 10_000:
            params["timeout"] = MAX_BASH_TIMEOUT_SECONDS
            notes.append(
                f"Parameter 'timeout' of {timeout} seconds exceeded the foreground"
                f" limit and was capped at {MAX_BASH_TIMEOUT_SECONDS} seconds."
            )
            return
        params["timeout"] = max(1, round(timeout / 1000))
        notes.append(
            f"Parameter 'timeout' is in seconds (at most {MAX_BASH_TIMEOUT_SECONDS});"
            f" {timeout} was read as milliseconds and applied as {params['timeout']}."
        )


def canonical_arguments(
    name: str, raw: object, *, schema: dict | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """``(arguments, notes)`` with ``raw`` mapped onto the schema of ``name``.

    A key the schema does not declare but :data:`PARAM_ALIASES` knows moves to
    its declared name (a declared name that was sent too wins), ``null`` on an
    optional parameter means "not given", and numeric, boolean and enumerated
    strings become their values. Keys that stay undeclared are returned as
    they are so the caller can still report them.
    """
    if not isinstance(raw, Mapping):
        return {}, ()
    schema = schema or SCHEMA_BY_NAME.get(name) or HISTORY_SCHEMAS.get(name)
    if schema is None:
        return dict(raw), ()
    parameters = schema["parameters"]
    properties: dict[str, Any] = parameters["properties"]
    required = set(parameters["required"])
    notes: list[str] = []
    source: Mapping[str, Any] = _grep_flags(raw, notes) if name == "Grep" else raw
    aliases = PARAM_ALIASES.get(name, {})
    folded = {key.lower(): key for key in properties}
    folded.update({alias.lower(): declared for alias, declared in aliases.items()})
    params: dict[str, Any] = {}
    for key, value in source.items():
        if key in properties:
            params[key] = value
            continue
        target = aliases.get(key) or folded.get(str(key).lower())
        if target is None:
            params[key] = value  # undeclared: reported by the caller
            continue
        if target in source:
            continue  # the declared name was sent too and wins
        params[target] = value
        if target != key:
            notes.append(f"Parameter {key!r} was applied as {target!r}.")
    for key in list(params):
        value = params[key]
        if value is None and key not in required:
            del params[key]
            continue
        spec = properties.get(key)
        if spec is None:
            continue
        params[key] = _coerce(value, spec)
        if params[key] != value:
            notes.append(_changed(key, value, params[key]))
    if name == "Read":
        _read_window(params, notes)
    elif name == "Bash":
        _bash_timeout(params, notes)
    return params, tuple(notes)


__all__ = [
    "BUILTIN_TOOLS",
    "PARAM_ALIASES",
    "TOOL_ALIASES",
    "canonical_arguments",
    "canonical_event",
    "canonical_tool_name",
]
