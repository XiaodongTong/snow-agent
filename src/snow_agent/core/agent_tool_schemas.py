"""JSON schemas, parameter validation and the failure signal of the built-in
agent's workspace tools.

``TOOL_SCHEMAS`` is what the model sees for ``Glob``, ``Grep``, ``Read``,
``Write``, ``Edit`` and ``Bash``; ``validate_params`` checks raw arguments
against one schema before a tool runs and returns the keys the schema does
not declare, which never fail the call (``ignored_parameters_note`` words
the note that names them to the model). The size caps a schema bakes into
its limits live here (``MAX_READ_LINES``, ``MAX_WRITE_BYTES``,
``MAX_PATH_LENGTH``) and ``agent_tools`` re-imports the ones its tools also
enforce at run time. A rejected argument raises ``ToolFailure``; a tool
returns failures to the model as ``tool_error`` envelopes, never raised.
"""

from __future__ import annotations

from typing import Any

from .agent_edit import MAX_EDIT_TEXT_BYTES
from .agent_shell import BASH_SCHEMA

#: Maximum number of lines returned by one Read call; also the schema max
#: for ``line_count`` and the default window when ``line_count`` is omitted.
MAX_READ_LINES = 2000


#: Maximum size in encoded bytes of one Write payload.
MAX_WRITE_BYTES = 256 * 1024


#: Maximum length accepted for one path or glob pattern string.
MAX_PATH_LENGTH = 4096


class ToolFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def tool_error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _string_schema(description: str, *, max_length: int, min_length: int = 1) -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": min_length,
        "maxLength": max_length,
        "description": description,
    }


def _integer_schema(description: str, *, minimum: int, maximum: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": minimum,
        "maximum": maximum,
        "description": description,
    }


def _build_schemas() -> list[dict[str, Any]]:
    """The six tool schemas; descriptions teach ordinary path semantics."""
    return [
        {
            "type": "function",
            "name": "Glob",
            "description": (
                "List regular files matching a glob pattern. The pattern is"
                " relative to 'path' when given and workspace-relative"
                " otherwise (absolute patterns and '..' are allowed) and"
                " supports '*' within one path segment, '?' for one"
                " character and '**' for zero or more whole segments, e.g."
                " 'notes/**/*.md'. Traversal starts at the pattern's static"
                " directory prefix and follows symlinks. Paths inside the"
                " workspace are returned workspace-relative, paths outside"
                " it as absolute posix paths. Results are capped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": _string_schema(
                        "Glob pattern (relative to 'path', or workspace-relative"
                        " or absolute), e.g. '**/*.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "path": _string_schema(
                        "Directory to search in (workspace-relative or"
                        " absolute); defaults to the workspace root.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Grep",
            "description": (
                "Search UTF-8 text files whose path matches a glob pattern"
                " (relative to 'path' when given and workspace-relative or"
                " absolute otherwise; '*', '?', '**' as in Glob; a pattern"
                " without '*' or '?' is one exact file path). By default query"
                " is a LITERAL substring (regex"
                " metacharacters match literally); set regex=true to"
                " interpret query as a regular expression matched against"
                " each line. Returns matches with the path, 1-based line"
                " number and the matched line. Scanning and match count"
                " are capped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": _string_schema(
                        "Literal text or regular expression to search for.",
                        max_length=1024,
                    ),
                    "pattern": _string_schema(
                        "Glob filter for the files to search (relative to"
                        " 'path', or workspace-relative or absolute), e.g."
                        " 'notes/*.md'; without '*' or '?' it is one exact"
                        " file path.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "path": _string_schema(
                        "Directory 'pattern' is relative to (workspace-relative"
                        " or absolute); defaults to the workspace root.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "regex": {
                        "type": "boolean",
                        "description": (
                            "Interpret query as a regular expression matched"
                            " against each line (default false: literal"
                            " substring)."
                        ),
                    },
                },
                "required": ["query", "pattern"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Read",
            "description": (
                "Read a UTF-8 text file at the given path (workspace-relative"
                " or absolute). Lines are numbered from 1; use start_line and"
                " line_count (both optional) to read large files in segments."
                " Returns the requested numbered lines and a truncated flag"
                " telling whether the file continues beyond the returned"
                " window. Directories and non-UTF-8 files are rejected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": _string_schema(
                        "File path (workspace-relative or absolute), e.g."
                        " 'notes/a.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "start_line": _integer_schema(
                        "First line to return (1-based). Defaults to 1.",
                        minimum=1,
                        maximum=10_000_000,
                    ),
                    "line_count": _integer_schema(
                        f"Number of lines to return (up to {MAX_READ_LINES};"
                        " defaults to the maximum).",
                        minimum=1,
                        maximum=MAX_READ_LINES,
                    ),
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Write",
            "description": (
                "Create a NEW UTF-8 text file at the given path"
                " (workspace-relative or absolute), or fully replace an"
                " existing regular file (atomic, with its permission bits"
                " preserved). The parent directory of a new file must"
                " already exist. For targeted changes inside an existing"
                " file prefer Edit; after writing, run tests or builds with"
                " Bash and fix what they report. Returns the path, the"
                " resulting size in bytes and 'change': 'created' or"
                " 'modified'. Content"
                f" capped at {MAX_WRITE_BYTES} bytes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": _string_schema(
                        "Target path (workspace-relative or absolute), e.g."
                        " 'out/summary.md'.",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "content": _string_schema(
                        "Full text content of the file (may be empty).",
                        max_length=MAX_WRITE_BYTES,
                        min_length=0,
                    ),
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "Edit",
            "description": (
                "Replace exactly one occurrence of old_text with new_text in"
                " an EXISTING UTF-8 text file at the given path"
                " (workspace-relative or absolute)."
                " Prefer Edit for targeted changes to files that already"
                " exist; use Write only to create a new file or rewrite a"
                " whole file, and Bash to run the tests or builds that"
                " verify the change. old_text must match the file content"
                " exactly and appear exactly once: zero matches and multiple"
                " matches are rejected with distinct errors and the file is"
                " left unchanged, so Read first and include enough"
                " surrounding lines to make the match unique. new_text may"
                " be empty to delete the matched text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": _string_schema(
                        "Path of the existing file (workspace-relative or"
                        " absolute).",
                        max_length=MAX_PATH_LENGTH,
                    ),
                    "old_text": _string_schema(
                        "Exact text to replace, unique in the file, copied"
                        " verbatim from a Read including indentation.",
                        max_length=MAX_EDIT_TEXT_BYTES,
                    ),
                    "new_text": _string_schema(
                        "Replacement text (may be empty to delete).",
                        max_length=MAX_EDIT_TEXT_BYTES,
                        min_length=0,
                    ),
                },
                "required": ["path", "old_text", "new_text"],
                "additionalProperties": False,
            },
        },
        BASH_SCHEMA,
    ]


TOOL_SCHEMAS = _build_schemas()


SCHEMA_BY_NAME = {schema["name"]: schema for schema in TOOL_SCHEMAS}


def accepted_parameters(schema: dict[str, Any]) -> str:
    """``query (required), pattern (required), path``: a schema's parameters in order."""
    parameters = schema["parameters"]
    required = set(parameters["required"])
    return ", ".join(
        f"{key} (required)" if key in required else key for key in parameters["properties"]
    )


def ignored_parameters_note(schema: dict[str, Any], ignored: tuple[str, ...]) -> str | None:
    """The result ``note`` naming the undeclared keys a call sent, or ``None``."""
    if not ignored:
        return None
    names = ", ".join(map(repr, ignored))
    return (
        f"Ignored unexpected parameter(s) {names}. Accepted parameters:"
        f" {accepted_parameters(schema)}."
    )


def validate_params(schema: dict[str, Any], params: object) -> tuple[str, ...]:
    """Check raw tool params against the schema; raise ``invalid_params``.

    Keys the schema does not declare never fail the call - models used to
    other agents' tool signatures send extra keys, and a provider does not
    guarantee ``additionalProperties: false``. They come back (in the order
    sent) so the caller can name them to the model with
    :func:`ignored_parameters_note`. Only a missing required parameter or a
    value of the wrong type or range raises, and a missing parameter is
    reported together with the accepted ones so the model corrects the call
    in one step.
    """
    if not isinstance(params, dict):
        raise ToolFailure("invalid_params", "Tool parameters must be a JSON object.")
    parameters = schema["parameters"]
    properties: dict[str, Any] = parameters["properties"]
    for key in parameters["required"]:
        if key not in params:
            raise ToolFailure(
                "invalid_params",
                f"Missing required parameter {key!r}. Accepted parameters:"
                f" {accepted_parameters(schema)}.",
            )
    for key, spec in properties.items():
        if key not in params:
            continue
        value = params[key]
        if spec["type"] == "string":
            if not isinstance(value, str):
                raise ToolFailure("invalid_params", f"Parameter {key!r} must be a string.")
            if len(value) < spec["minLength"]:
                raise ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at least {spec['minLength']} character(s).",
                )
            if len(value) > spec["maxLength"]:
                raise ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at most {spec['maxLength']} characters.",
                )
        elif spec["type"] == "boolean":
            if not isinstance(value, bool):
                raise ToolFailure("invalid_params", f"Parameter {key!r} must be a boolean.")
        else:  # integer
            if not isinstance(value, int) or isinstance(value, bool):
                raise ToolFailure("invalid_params", f"Parameter {key!r} must be an integer.")
            if value < spec["minimum"]:
                raise ToolFailure(
                    "invalid_params", f"Parameter {key!r} must be >= {spec['minimum']}."
                )
            if value > spec["maximum"]:
                raise ToolFailure(
                    "invalid_params", f"Parameter {key!r} must be <= {spec['maximum']}."
                )
    return tuple(key for key in params if key not in properties)
