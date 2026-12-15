"""WebFetch and WebSearch: the built-in agent's tools for reading the web.

``WebTools`` owns the two tools behind the same ``schemas`` / ``execute`` /
``interrupt`` surface as the other tool sets, so the agent loop drives them
like any other tool: a call runs on the loop's worker thread, its result is
the usual ``{"ok": ..., "data"|"error"}`` envelope, and stopping the turn
calls :meth:`WebTools.interrupt` from the event-loop thread.

WebFetch needs no configuration. A page longer than the text limit is saved
whole as a new file under ``web-fetch/`` in the state directory, and the
result names that file and the line to continue at. WebSearch always exists:
with no configured provider it returns ``web_search_unconfigured`` with the
exact commands that configure one, and a failing web call never affects the
other tools or the session. A WebSearch call reads the configuration at call
time, so a provider added inside a running session serves the next call.

Each call registers an independent abort scope before validation. Stopping
interrupts all active sockets and prevents later redirects or provider retries.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Any

from .agent_tool_cancel import tool_cancelled
from .agent_tool_schemas import accepted_parameters, ignored_parameters_note
from .config import resolve_config_dir
from .logutil import log_event
from .web_fetch import MAX_URL_CHARS, SAVED_DIR_NAME, FetchFailure, fetch_url
from .web_http import AbortScope, WebAborted
from .web_search import DEFAULT_SEARCH_RESULTS, MAX_QUERY_CHARS, MAX_SEARCH_RESULTS, run_search

_PARAM_SPECS: dict[str, dict[str, dict[str, Any]]] = {
    "WebFetch": {
        "url": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_URL_CHARS,
            "description": "Absolute http:// or https:// URL to read.",
        },
    },
    "WebSearch": {
        "query": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_QUERY_CHARS,
            "description": "Search keywords, in the language of the expected results.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_SEARCH_RESULTS,
            "description": (
                f"Maximum results to return (1-{MAX_SEARCH_RESULTS},"
                f" default {DEFAULT_SEARCH_RESULTS})."
            ),
        },
    },
}

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "WebFetch": (
        "Read one web page or text resource over http(s) and return its"
        " readable text. HTML pages come back converted (title, headings,"
        " lists, tables and links); plain text, JSON and source files come"
        " back as they are. Redirects are followed. Use it to read"
        " documentation, API references, issues and release notes the user"
        " mentions or that a search result points at. No credentials are"
        " needed; binary content, non-http(s) URLs and HTTP errors return an"
        " explicit error with the status code. A page longer than the text"
        " limit comes back as its first lines followed by the path of a file"
        " holding all of it and the line to continue from with Read."
    ),
    "WebSearch": (
        "Search the web by keywords and return a list of results with title,"
        " url and a snippet; cite these URLs and read them with WebFetch for"
        " details. Use it for anything likely to have changed since training"
        " (new library versions, recent errors, current APIs) and when the"
        " workspace has no answer. Requires a configured search provider: the"
        " error says exactly how to configure one."
    ),
}

_TOOL_REQUIRED: dict[str, tuple[str, ...]] = {
    "WebFetch": ("url",),
    "WebSearch": ("query",),
}


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    error.update(extra)
    return {"ok": False, "error": error}


def _build_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": name,
            "description": _TOOL_DESCRIPTIONS[name],
            "parameters": {
                "type": "object",
                "properties": copy.deepcopy(_PARAM_SPECS[name]),
                "required": list(_TOOL_REQUIRED[name]),
                "additionalProperties": False,
            },
        }
        for name in ("WebFetch", "WebSearch")
    ]


_TOOL_SCHEMAS = _build_schemas()
_SCHEMA_BY_NAME = {schema["name"]: schema for schema in _TOOL_SCHEMAS}


class _ToolFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _validate_params(schema: dict[str, Any], params: object) -> tuple[str, ...]:
    """Check raw tool params against the schema; raise ``invalid_params``.

    Like the workspace tools: keys the schema does not declare come back
    (never fail the call) so the caller can name them to the model, and a
    missing required parameter is reported together with the accepted ones
    so the model corrects the call in one step.
    """
    if not isinstance(params, dict):
        raise _ToolFailure("invalid_params", "Tool parameters must be a JSON object.")
    parameters = schema["parameters"]
    properties: dict[str, Any] = parameters["properties"]
    for key in parameters["required"]:
        if key not in params:
            raise _ToolFailure(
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
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be a string.")
            if not spec["minLength"] <= len(value.strip()) <= spec["maxLength"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be"
                    f" {spec['minLength']}-{spec['maxLength']} characters.",
                )
        else:  # integer
            if not isinstance(value, int) or isinstance(value, bool):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be an integer.")
            if not spec["minimum"] <= value <= spec["maximum"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be between {spec['minimum']}"
                    f" and {spec['maximum']}.",
                )
    return tuple(key for key in params if key not in properties)


class WebTools:
    """The WebFetch / WebSearch tools; safely interruptible at any time."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._scopes: set[AbortScope] = set()
        #: Where a page longer than the text limit is saved whole; absolute,
        #: since the Read tool resolves a relative path against the workspace.
        self._save_dir = resolve_config_dir(config_dir).absolute() / SAVED_DIR_NAME

    # ---- interruption -----------------------------------------------------------

    def interrupt(self) -> None:
        """Abort exactly the active calls, without holding the lock during I/O."""
        with self._lock:
            active = tuple(self._scopes)
        for scope in active:
            scope.abort()

    # ---- execution --------------------------------------------------------------

    def schemas(self) -> list[dict]:
        """JSON Schemas of WebFetch and WebSearch (fresh copies)."""
        return copy.deepcopy(_TOOL_SCHEMAS)

    def execute(self, name: str, params: dict) -> dict:
        """Run one web tool call; always returns a result envelope."""
        if not isinstance(name, str) or name not in _SCHEMA_BY_NAME:
            result = _error("unknown_tool", f"Unknown tool {name!r}.")
        else:
            scope = AbortScope()
            with self._lock:
                self._scopes.add(scope)
            try:
                if tool_cancelled():
                    scope.abort()
                result = self._run(name, params, scope)
            finally:
                with self._lock:
                    self._scopes.remove(scope)
        if result["ok"]:
            log_event("agent_tool", tool=name, ok=True)
        else:
            log_event("agent_tool", tool=name, ok=False, code=result["error"]["code"])
        return result

    def _run(self, name: str, params: dict, scope: AbortScope) -> dict[str, Any]:
        """Validate, then run one call inside its own abort scope."""
        schema = _SCHEMA_BY_NAME[name]
        try:
            ignored = _validate_params(schema, params)
        except _ToolFailure as failure:
            return _error(failure.code, failure.message)
        try:
            scope.check()
            if name == "WebFetch":
                result = {
                    "ok": True,
                    "data": fetch_url(params["url"].strip(), scope=scope, save_dir=self._save_dir),
                }
            else:
                result = run_search(
                    params["query"].strip(),
                    params.get("limit", DEFAULT_SEARCH_RESULTS),
                    scope=scope,
                )
        except WebAborted:
            result = {"ok": False, "error": {"code": "cancelled", "message": "The call was stopped."}}
        except FetchFailure as failure:
            status = {"status_code": failure.status_code} if failure.status_code is not None else {}
            result = _error(failure.code, failure.message, **status)
        except OSError:
            result = _error("io_error", f"Tool {name} failed with an operating-system error.")
        note = ignored_parameters_note(schema, ignored)
        if note is not None:
            result["note"] = note
        return result


__all__ = ["WebTools"]
