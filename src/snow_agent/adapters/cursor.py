"""Shared Grok Build and legacy Cursor Agent CLI adapter."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    run_probe,
    version_check,
)
from ..core.delegation_model_policy import (
    compose_cursor_model_id,
    decide_cursor_auto,
    decide_cursor_explicit,
)
from ..core.delegation_targets import GROK_BUILD_LABEL
from ..core.errors import SnowError
from ..core.model_catalog import parse_cursor_catalog
from ..core.model_ids import split_flat_model_id
from ..core.model_selection import ModelSelection, write_selection
from ..core.runtime_exec import module_command
from ._process import JsonlProcess, spawn_jsonl_agent

STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
BINARY_OVERRIDES = ("SNOW_GROK_AGENT_PATH", "SNOW_CURSOR_AGENT_PATH")
BINARY_CANDIDATES = ("grok", "cursor-agent", "agent")
# Which edition a file name or override variable announces (True = Grok Build).
_ANNOUNCED = {
    "grok": True,
    "SNOW_GROK_AGENT_PATH": True,
    "cursor-agent": False,
    "SNOW_CURSOR_AGENT_PATH": False,
}
_INSTALL = "Install Grok Build or set SNOW_GROK_AGENT_PATH (SNOW_CURSOR_AGENT_PATH also works)"
_LOGIN = "Run 'grok login' or set XAI_API_KEY on the execution device"
_MODELS = "Run 'snow-agent delegate models --agent grok' to inspect the live model ids."
_LEGACY_VERSION = re.compile(r"(\d{4})\.(\d{1,2})\.(\d{1,2})-[0-9a-fA-F]+")
_GROK_VERSION = re.compile(r"grok (\d+\.\d+\.\d+(?:-[\w.-]+)?)(?:[ \t].*)?")
_API_KEY_NOTICE = re.compile(r"^You are using (XAI_API_KEY|CURSOR_API_KEY)\.$", re.MULTILINE)
_BASE_FLAGS = ("--print", "--output-format", "stream-json", "--force", "--trust")
NOTE = "Grok Build (aliases: cursor, grok, grok-build); sessions use --resume without create-chat"


@dataclass(frozen=True)
class _Binary:
    path: str
    version: str
    grok: bool


def _announced(source: str, path: str) -> bool | None:
    """The edition a binary is named after by its file name or override variable."""
    return _ANNOUNCED.get(Path(path).name, _ANNOUNCED.get(source))


def _fingerprint(
    path: str, *, generic: bool = False, announced: bool | None = None
) -> _Binary | None:
    """Bare semver from about is ambiguous; Grok has a branded version banner.

    A binary whose banner Snow cannot read keeps the edition its name
    announces, so a rebranded upgrade still launches with its product's flags;
    only the generic PATH ``agent`` needs a readable fingerprint.
    """
    try:
        probe = run_probe([path, "--version"], timeout_s=15.0)
        banner = probe.stdout.strip() if probe.returncode == 0 else ""
        match = _GROK_VERSION.fullmatch(banner)
        if match:
            return _Binary(path, f"grok {match[1]}", grok=True)
        legacy = _LEGACY_VERSION.fullmatch(banner)
        if legacy and not generic:
            return _Binary(path, banner, grok=False)
        if announced is not None:
            return _Binary(path, banner or "unrecognized version output", grok=announced)
        # A bare date version alone cannot establish the product behind PATH 'agent'.
        about = run_probe([path, "about", "--format", "json"], timeout_s=15.0)
        payload = json.loads(about.stdout) if about.returncode == 0 else None
        version = payload.get("cliVersion", "") if isinstance(payload, dict) else ""
        version = version.strip() if isinstance(version, str) else ""
        if _LEGACY_VERSION.fullmatch(version):
            return _Binary(path, version, grok=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _discover_binary(override_path: str | None = None) -> tuple[_Binary | None, str | None]:
    overrides = (("configured binary", override_path),) if override_path else (
        (source, os.environ.get(source, "").strip()) for source in BINARY_OVERRIDES
    )
    for source, path in overrides:
        if not path:
            continue
        if not Path(path).is_file() or not os.access(path, os.X_OK):
            return None, (
                f"{source} points to a missing file or non-executable {GROK_BUILD_LABEL}"
            )
        binary = _fingerprint(str(Path(path).absolute()), announced=_announced(source, path))
        reason = f"{source}: unrecognized version output for {GROK_BUILD_LABEL}"
        return binary, None if binary else reason

    found_candidate = False
    for name in BINARY_CANDIDATES:
        path = shutil.which(name)
        if not path:
            continue
        found_candidate = True
        binary = _fingerprint(
            str(Path(path).absolute()),
            generic=name == "agent",
            announced=None if name == "agent" else _announced(name, path),
        )
        if binary:
            return binary, None
    detail = (
        "unrecognized version output from PATH candidates"
        if found_candidate else "'grok', 'cursor-agent' and 'agent' not found on PATH"
    )
    return None, f"{GROK_BUILD_LABEL} unavailable ({detail}); {_INSTALL}"


def _login_state(binary: str) -> tuple[bool, str]:
    for name in ("XAI_API_KEY", "CURSOR_API_KEY"):
        if os.environ.get(name, "").strip():
            return True, f"{name} is set"
    try:
        status = run_probe([binary, "status", "--format", "json"])
        payload = json.loads(status.stdout) if status.returncode == 0 else None
        if isinstance(payload, dict) and payload.get("isAuthenticated") is True:
            return True, "authenticated"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        models = run_probe([binary, "models"])
        notice = _API_KEY_NOTICE.search(f"{models.stdout}\n{models.stderr}")
        if models.returncode == 0 and notice:
            return True, f"CLI reports using {notice[1]}"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return False, "Not logged in or using an API key"


def probe() -> ProbeResult:
    """Check the executable, its edition and the native authentication."""
    result = ProbeResult(agent="cursor", available=True, note=NOTE)
    binary, reason = _discover_binary()
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary.path})
    result.checks.append(version_check(binary.version))
    logged_in, detail = _login_state(binary.path)
    result.checks.append({
        "name": "login", "result": "pass" if logged_in else "fail", "detail": detail
    })
    result.available = logged_in
    if not logged_in:
        result.unavailable_reason = f"{GROK_BUILD_LABEL} is not logged in; {_LOGIN}"
    return result


def _require_binary(override_path: str | None = None) -> _Binary:
    binary, reason = _discover_binary(override_path)
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            reason,
            next_steps=(f"{_INSTALL}.",),
        )
    return binary


def _read_catalog(binary: _Binary) -> dict:
    try:
        raw = run_probe([binary.path, "models"], timeout_s=60.0)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _catalog_error() from None
    if raw.returncode == 0:
        parsed = parse_cursor_catalog(raw.stdout)
        if parsed["providers"][0]["models"]:
            return parsed
    raise _catalog_error()


def _catalog_error() -> SnowError:
    return SnowError(
        "agent_catalog_unavailable",
        f"{GROK_BUILD_LABEL} did not return a readable model catalog.",
        next_steps=(f"{_LOGIN}.", "Check the output of 'grok models' on the execution device."),
    )


def catalog() -> dict:
    return _read_catalog(_require_binary())


def _invalid(selection: ModelSelection, why: str) -> SnowError:
    return SnowError(
        "agent_model_invalid",
        f"The Grok Build model selection was rejected: {why}.",
        next_steps=(_MODELS,),
        details=selection.to_json(),
    )


def composed_model_id(selection: ModelSelection) -> str:
    """Compose the native id for the legacy Cursor CLI."""
    try:
        return compose_cursor_model_id(selection.model or "", selection.reasoning, selection.fast)
    except SnowError as err:
        raise _invalid(selection, err.message) from err


def launch_model_args(selection: ModelSelection, task_dir: Path, binary: _Binary) -> list[str]:
    data = _read_catalog(binary)
    ids = [entry["model"] for entry in data["providers"][0]["models"]]
    if selection.model:
        _, effort, fast = split_flat_model_id(selection.model.lower())
        if (selection.fast or fast) and not data["fast_supported"]:
            raise _invalid(selection, "this target currently offers no fast tier")
        if binary.grok:
            model = selection.model
            if selection.fast and not fast:
                model = f"{model}-fast"
            if effort and selection.reasoning and effort != selection.reasoning:
                raise _invalid(selection, f"model {model!r} already pins reasoning {effort!r}")
        else:
            model = composed_model_id(selection)
        decision = decide_cursor_explicit(model, ids)
    else:
        if selection.reasoning or selection.fast:
            raise _invalid(selection, "--reasoning and --fast require --model")
        native = (data.get("native_default") or {}).get("model")
        decision = decide_cursor_auto(native, ids)
        if decision.ok and decision.model:
            write_selection(task_dir, ModelSelection(model=decision.model))
    if not decision.ok or not decision.model:
        raise decision.as_error()
    args = ["--model", decision.model]
    if binary.grok and selection.reasoning:
        args += ["--reasoning-effort", selection.reasoning]
    return args


class CursorProcess(JsonlProcess):
    """Read native session ids and keep raw CLI diagnostics out of task logs."""

    def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        while self._proc.stderr.read(8192):
            self.stderr_tail = f"{GROK_BUILD_LABEL} wrote to stderr; check the execution device."

    def _handle_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "snow.workspace_trust_required":
            self.startup_error = SnowError(
                "workspace_trust_required",
                f"{GROK_BUILD_LABEL} requires directory trust despite --trust.",
            )
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        if kind == "result" or (
            kind == "system" and event.get("subtype") == "init" and self.session_id is None
        ):
            self.session_id = session_id


class CursorAdapter:
    """Launch and resume both editions of the same delegation product."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _argv(self, spec: AgentStartSpec, *, session_id: str | None = None) -> list[str]:
        binary = _require_binary(self._binary)
        selection = spec.selection or ModelSelection()
        flags = list(_BASE_FLAGS)
        if binary.grok:
            flags.append("--always-approve")
        argv = [binary.path]
        if session_id is not None:
            argv += ["--resume", session_id]
        argv += [
            *flags,
            *launch_model_args(selection, spec.task_dir, binary),
            "--workspace",
            str(spec.cwd),
        ]
        cwd = spec.cwd.resolve()
        task_dir = spec.task_dir.resolve()
        # Grok Build restores the session's folders and rejects --add-dir
        # alongside --resume. Legacy Cursor accepts the two together.
        inherits_folders = binary.grok and session_id is not None
        if not inherits_folders and not (
            cwd.is_relative_to(task_dir) or task_dir.is_relative_to(cwd)
        ):
            argv += ["--add-dir", str(spec.task_dir)]
        return [*argv, spec.prompt]

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> CursorProcess:
        argv = module_command("snow_agent.adapters._cursor_launch", *argv)
        return spawn_jsonl_agent(
            argv,
            spec,
            product=GROK_BUILD_LABEL,
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=False,
            process_cls=CursorProcess,
        )

    def start(self, spec: AgentStartSpec) -> CursorProcess:
        return self._spawn(self._argv(spec), spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> CursorProcess:
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        return self._spawn(self._argv(spec, session_id=session_id), spec)


Adapter = CursorAdapter
