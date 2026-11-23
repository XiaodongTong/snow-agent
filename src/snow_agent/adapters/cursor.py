"""Cursor Agent CLI (``agent`` / ``cursor-agent``) adapter for delegated execution.

Launch contract (research-verified on 2026.11.13-eacade1,
docs/agent-delegation-research/cursor.md):
``cursor-agent --print --output-format stream-json --force --trust
--model <policy id> --workspace <project> --add-dir <task-dir> <prompt>``
with the prompt as a
positional argv value (``--print``/``-p`` is a boolean flag, unlike
Antigravity's ``-p <prompt>``). The first ``system/init`` stream-json event
carries ``session_id``; resume prepends ``--resume <chatId>``. Do **not** call
``create-chat`` — it prints an id then hangs on the verified build.
Unattended authorization requires ``--force`` (alias ``--yolo``) plus
``--trust`` so headless runs neither prompt for workspace trust nor soft-deny
tool actions. ``subtype=success`` / exit 0 only mean the turn ended; business
success is decided by the workflow core. Binary discovery prefers the
specific ``cursor-agent`` name (and ``SNOW_CURSOR_AGENT_PATH``) over the
generic ``agent`` PATH entry, then fingerprints with ``about --format json`` /
the dated ``YYYY.MM.DD-<hash>`` version string.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
from pathlib import Path

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    run_probe,
)
from ..core.errors import SnowError
from ..core.model_catalog import parse_cursor_catalog
from ..core.model_selection import ModelSelection, write_selection
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "cursor"
MINIMUM_VERSION = (2026, 11, 13)
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
BINARY_OVERRIDE_ENV = "SNOW_CURSOR_AGENT_PATH"
BINARY_CANDIDATES = ("cursor-agent", "agent")
_VERSION_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})(?:-[0-9a-fA-F]+)?\s*$")
_BASE_FLAGS = (
    "--print",
    "--output-format",
    "stream-json",
    "--force",
    "--trust",
)
NOTE = (
    "cursor headless via agent/cursor-agent CLI; prefer cursor-agent or"
    f" {BINARY_OVERRIDE_ENV}; create-chat is not used (hangs after printing id)"
)
_STDERR_TAIL = 400


def _version_supported(version: str) -> tuple[bool, str]:
    match = _VERSION_RE.match(version.strip())
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    triple = tuple(int(part) for part in match.groups())
    if triple >= MINIMUM_VERSION:
        return True, ""
    dots = ".".join(str(part) for part in triple)
    required = ".".join(str(part) for part in MINIMUM_VERSION)
    return (
        False,
        f"version {dots} is below the required minimum {required}"
        " (verified baseline 2026.11.13-eacade1)",
    )


def _looks_like_cursor(binary: str) -> tuple[bool, str]:
    """Fingerprint a candidate so a random PATH ``agent`` is not accepted."""
    try:
        about = run_probe([binary, "about", "--format", "json"], timeout_s=15.0)
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        return False, f"cursor about failed: {err}"
    if about.returncode == 0 and about.stdout.strip():
        try:
            payload = json.loads(about.stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            cli_version = payload.get("cliVersion")
            # A version-shaped cliVersion fingerprints Cursor even below the
            # baseline: probe()'s version gate then reports the exact failure.
            if isinstance(cli_version, str) and _VERSION_RE.match(cli_version.strip()):
                return True, cli_version.strip()
    try:
        version = run_probe([binary, "--version"], timeout_s=15.0).stdout
    except Exception as err:  # noqa: BLE001
        return False, f"cursor --version failed: {err}"
    ok, detail = _version_supported(version)
    if ok:
        return True, version.strip()
    return False, detail or version.strip()


def discover_binary() -> tuple[str | None, str | None]:
    """Locate the Cursor Agent CLI; returns ``(path, unavailable_reason)``."""
    override = os.environ.get(BINARY_OVERRIDE_ENV, "").strip()
    if override:
        path = Path(override)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path), None
        return None, f"{BINARY_OVERRIDE_ENV} points to a missing file: {override}"
    generic_path: str | None = None
    generic_detail = ""
    for name in BINARY_CANDIDATES:
        found = shutil.which(name)
        if not found:
            continue
        ok, detail = _looks_like_cursor(found)
        if ok:
            return found, None
        if name == "cursor-agent":
            return None, (
                f"found {found!r} but it did not look like Cursor Agent CLI:"
                f" {detail}"
            )
        generic_path, generic_detail = found, detail
    if generic_path is not None:
        return None, (
            f"found {generic_path!r} but it did not look like Cursor Agent CLI:"
            f" {generic_detail}; install Cursor CLI or set {BINARY_OVERRIDE_ENV}"
        )
    return None, (
        "the Cursor Agent CLI (cursor-agent/agent) was not found on PATH;"
        f" install it or set {BINARY_OVERRIDE_ENV}"
    )


def _login_state(binary: str) -> tuple[bool, str]:
    api_key = os.environ.get("CURSOR_API_KEY", "").strip()
    if api_key:
        return True, "CURSOR_API_KEY is set"
    try:
        status = run_probe([binary, "status", "--format", "json"], timeout_s=30.0)
    except Exception as err:  # noqa: BLE001
        return False, f"cursor status failed: {err}"
    detail = (status.stdout or status.stderr).strip()[-_STDERR_TAIL:]
    if status.returncode == 0 and status.stdout.strip():
        try:
            payload = json.loads(status.stdout)
        except json.JSONDecodeError:
            return False, detail or "status did not return JSON"
        if isinstance(payload, dict) and payload.get("isAuthenticated"):
            method = payload.get("status") or "authenticated"
            return True, f"authenticated ({method})"
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("message") or "")
        return False, message or detail or "Not logged in"
    return False, detail or f"status exited {status.returncode}"


def catalog() -> dict:
    """The account's model directory (``agent models``); ids are flat.

    Raises ``agent_catalog_unavailable`` when the listing cannot be read;
    validators treat that as pass-through.
    """
    binary, reason = discover_binary()
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot read the cursor model catalog: {reason}.",
            next_steps=(
                "Install the Cursor Agent CLI (cursor.com/install) or set"
                f" {BINARY_OVERRIDE_ENV} to the cursor-agent binary.",
            ),
        )
    raw = run_probe([binary, "models"], timeout_s=60.0)
    if raw.returncode != 0:
        raise SnowError(
            "agent_catalog_unavailable",
            f"agent models exited {raw.returncode}.",
            next_steps=(raw.stderr.strip()[-400:] or "Check the cursor login on this device.",),
        )
    parsed = parse_cursor_catalog(raw.stdout)
    if not parsed["providers"][0]["models"]:
        raise SnowError(
            "agent_catalog_unavailable",
            "agent models returned no parsable model entries.",
            next_steps=("Run 'agent models' on this device and check its output.",),
        )
    return parsed


def composed_model_id(selection: ModelSelection) -> str:
    """Compose the flat account id from base / reasoning / fast parts.

    The account namespace spells reasoning and the fast tier as suffixes
    (``grok-4.7-low``, ``gpt-5.3-codex-low-fast``); an id that already ends
    with a known effort suffix passes through verbatim, and composing on top
    of it is rejected instead of guessing the native precedence.
    """
    from ..core.delegation_model_policy import compose_cursor_model_id

    try:
        return compose_cursor_model_id(
            selection.model or "", selection.reasoning, selection.fast
        )
    except SnowError as err:
        raise _invalid(selection, err.message) from err


def launch_model_args(selection: ModelSelection, task_dir: Path) -> list[str]:
    """``--model`` for the policy choice. Never omits the flag.

    An empty request is resolved from the account catalog and written into
    ``model-selection.json`` so later rounds keep that standard id. An
    explicit or already pinned id is rechecked and not replaced.
    """
    from ..core.delegation_model_policy import (
        decide_cursor_auto,
        decide_cursor_explicit,
        structural_cursor,
    )

    if selection.model:
        composed = composed_model_id(selection)
        structural = structural_cursor(composed)
        if not structural.ok:
            raise structural.as_error()
        try:
            data = catalog()
        except SnowError:
            if structural.fast:
                raise SnowError(
                    "agent_catalog_unavailable",
                    "Cursor fast tier needs the account catalog to confirm"
                    " support; Snow will not launch it while the catalog is unread.",
                    next_steps=(
                        "Run 'snow-agent delegate models --agent cursor' once"
                        " the account catalog is readable.",
                    ),
                ) from None
            return ["--model", composed]
        ids = [entry["model"] for entry in data["providers"][0]["models"]]
        decision = decide_cursor_explicit(composed, ids)
    else:
        if selection.reasoning or selection.fast:
            composed_model_id(selection)
        data = catalog()
        ids = [entry["model"] for entry in data["providers"][0]["models"]]
        native_default = data.get("native_default")
        native = native_default.get("model") if isinstance(native_default, dict) else None
        if not isinstance(native, str):
            native = None
        decision = decide_cursor_auto(native, ids)
        if decision.ok and decision.model:
            write_selection(task_dir, ModelSelection(model=decision.model))
    if not decision.ok or not decision.model:
        raise decision.as_error()
    return ["--model", decision.model]


def validate_selection(selection: ModelSelection) -> None:
    """Check the composed id against the live catalog when it is readable."""
    if selection.is_empty() or not selection.model:
        if selection.model or selection.reasoning or selection.fast:
            composed_model_id(selection)  # still enforce composition conflicts
        return
    model_id = composed_model_id(selection)
    try:
        data = catalog()
    except SnowError:
        return
    ids = {entry["model"] for entry in data["providers"][0]["models"]}
    if model_id not in ids:
        raise _invalid(selection, f"model {model_id!r} is not in the catalog")


def _invalid(selection: ModelSelection, why: str) -> SnowError:
    return SnowError(
        "agent_model_invalid",
        f"The cursor model selection was rejected: {why}.",
        next_steps=(
            "Run 'snow-agent delegate models --agent cursor' for the model"
            " ids this device's account offers.",
        ),
        details=selection.to_json(),
    )


def selection_args(selection: ModelSelection) -> list[str]:
    """``--model <composed-id>`` when a selection names a model."""
    if not selection.model:
        return []
    return ["--model", composed_model_id(selection)]


def probe() -> ProbeResult:
    """Check binary fingerprint, version baseline and login / API key."""
    result = ProbeResult(agent=AGENT_NAME, available=True, note=NOTE)
    binary, reason = discover_binary()
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary})
    try:
        version = run_probe([binary, "--version"]).stdout
    except Exception as err:  # noqa: BLE001
        result.available = False
        reason = f"cursor --version failed: {err}"
        result.unavailable_reason = reason
        result.checks.append({"name": "version", "result": "fail", "detail": reason})
        return result
    ok, detail = _version_supported(version)
    result.checks.append(
        {
            "name": "version",
            "result": "pass" if ok else "fail",
            "detail": detail or version.strip(),
        }
    )
    if not ok:
        result.available = False
        result.unavailable_reason = detail
        return result
    logged_in, login_detail = _login_state(binary)
    result.checks.append(
        {
            "name": "login",
            "result": "pass" if logged_in else "fail",
            "detail": login_detail,
        }
    )
    if not logged_in:
        result.available = False
        result.unavailable_reason = (
            "cursor is not logged in on this device; run 'agent login' or set"
            " CURSOR_API_KEY"
        )
    return result


class CursorProcess(JsonlProcess):
    """One ``agent --print`` round: session_id from init/result events."""

    def _handle_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            session_id = event.get("session_id")
            if self.session_id is None and isinstance(session_id, str) and session_id:
                self.session_id = session_id
        elif kind == "result":
            session_id = event.get("session_id")
            if isinstance(session_id, str) and session_id:
                self.session_id = session_id


class CursorAdapter:
    """Launch and resume Cursor Agent CLI rounds with the verified argument set."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        binary, reason = discover_binary()
        if binary is None:
            raise SnowError(
                "agent_binary_missing",
                f"Cannot start cursor: {reason}.",
                next_steps=(
                    "Install the Cursor Agent CLI (cursor.com/install) or set"
                    f" {BINARY_OVERRIDE_ENV} to the cursor-agent binary.",
                ),
            )
        return binary

    def _argv(self, spec: AgentStartSpec, *, session_id: str | None = None) -> list[str]:
        binary = self._resolve_binary()
        selection = spec.selection or ModelSelection()
        # --resume before the positional prompt so parsers never treat the chat
        # id as prompt text; --print is a boolean flag (prompt is positional).
        argv = [binary]
        if session_id is not None:
            argv += ["--resume", session_id]
        argv += [
            *_BASE_FLAGS,
            *launch_model_args(selection, spec.task_dir),
            "--workspace",
            str(spec.cwd),
            "--add-dir",
            str(spec.task_dir),
            spec.prompt,
        ]
        return argv

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> CursorProcess:
        return spawn_jsonl_agent(
            argv,
            spec,
            product="cursor",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=False,
            process_cls=CursorProcess,
        )

    def start(self, spec: AgentStartSpec) -> CursorProcess:
        """Fresh session: prompt as the trailing positional argument."""
        return self._spawn(self._argv(spec), spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> CursorProcess:
        """Continue the same chat with ``--resume <chatId>``."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        return self._spawn(self._argv(spec, session_id=session_id), spec)


Adapter = CursorAdapter
