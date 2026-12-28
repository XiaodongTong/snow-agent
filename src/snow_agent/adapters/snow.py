"""Run the built-in agent with the worker's interpreter and configuration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core import platform_proc as pp
from ..core.agent_adapters import AgentStartSpec, ProbeResult
from ..core.agent_models import describe_models, load_models_config, read_api_key, select_model
from ..core.agent_session_store import SessionStore
from ..core.errors import SnowError
from ..core.model_selection import ModelSelection
from ..core.runtime_exec import module_command
from ._process import JsonlProcess, spawn_jsonl_agent

# agent run handles SIGINT by stopping its tool processes, including background Bash.
APPEND_MODE = "steer"
STOP_SEQUENCE = ((pp.STOP_INT, 10.0), (pp.STOP_KILL, 5.0))


def probe() -> ProbeResult:
    """Check the default model locally without issuing a model request."""
    try:
        entry = select_model(load_models_config())
        read_api_key(entry)
    except SnowError as err:
        return ProbeResult(
            agent="snow",
            available=False,
            unavailable_reason=err.message,
            checks=[{"name": "default_model", "result": "fail", "detail": err.code}],
        )
    return ProbeResult(
        agent="snow",
        available=True,
        note=f"default model: {entry.id}",
        checks=[{"name": "default_model", "result": "pass", "detail": entry.id}],
    )


def catalog() -> dict[str, Any]:
    """Expose only configured selection ids, including manual aliases."""
    try:
        models = describe_models(load_models_config())
    except SnowError as err:
        raise SnowError(
            "agent_catalog_unavailable",
            err.message,
            next_steps=("Run 'snow-agent agent models' on the execution device.",),
            details={"reason": err.code},
        ) from err
    groups: dict[str, list[dict[str, Any]]] = {}
    default = None
    for model in models:
        provider = model["provider"]
        groups.setdefault(provider, []).append(
            {
                "model": model["id"],
                "reasoning": model["reasoning_levels"],
                "default_reasoning": model["default_reasoning"],
                "fast": False,
            }
        )
        if model["default"]:
            default = {
                "provider": provider,
                "model": model["id"],
                "reasoning": model["default_reasoning"],
            }
    return {
        "agent": "snow",
        "source": "models.yaml",
        "source_command": "snow-agent agent models --json",
        "provider_mode": "optional",
        "fast_supported": False,
        "providers": [{"provider": key, "models": rows} for key, rows in groups.items()],
        "default": default,
        "notes": "Use the configured id as --model. Omit it to use the last saved selection.",
    }


def selection_args(selection: ModelSelection) -> list[str]:
    argv = []
    if selection.model:
        model = selection.model
        if selection.provider:
            config = load_models_config()
            ids = {entry.id for entry in config.entries if entry.provider == selection.provider}
            if model not in ids:
                model = f"{selection.provider}/{model}"
            if model not in ids:
                raise SnowError(
                    "agent_model_invalid",
                    "The selected Snow provider has no such model.",
                    next_steps=("Run 'snow-agent delegate models --agent snow'.",),
                )
        argv.extend(["--model", model])
    if selection.reasoning:
        argv.extend(["--reasoning", selection.reasoning])
    return argv


class SnowProcess(JsonlProcess):
    """agent run emits one multi-line JSON envelope at turn end."""

    steer_socket: Path | None = None

    def steer(self, text: str) -> bool:
        from ..core.agent_steer import send

        return self.steer_socket is not None and send(self.steer_socket, text)

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        try:
            result = json.load(self._proc.stdout)
        except (ValueError, OSError):
            return
        if not isinstance(result, dict):
            return
        if result.get("ok"):
            self.session_id = result.get("session_id")
        else:
            error = result.get("error", {})
            details = error.get("details", {})
            if details.get("recovery"):
                self.session_id = details.get("session_id")
            # Never copy the reply, model output or tool arguments to task diagnostics.
            self._error_code = error.get("code")

    def wait(self, timeout: float | None = None) -> int | None:
        rc = super().wait(timeout)
        if code := getattr(self, "_error_code", None):
            self.stderr_tail = f"agent run: {code}"
        return rc


class SnowAdapter:
    def start(self, spec: AgentStartSpec) -> JsonlProcess:
        return self._launch(spec, None)

    def resume(self, session_id: str, spec: AgentStartSpec) -> JsonlProcess:
        if not session_id:
            raise SnowError("agent_session_missing", "Cannot resume without a Snow session id.")
        return self._launch(spec, session_id)

    def _launch(self, spec: AgentStartSpec, session_id: str | None) -> JsonlProcess:
        argv = module_command(
            "snow_agent",
            "agent",
            "run",
            "--cwd",
            str(spec.cwd),
            "--json",
        )
        if spec.steer_socket:
            argv.extend(["--steer-socket", str(spec.steer_socket)])
        if session_id:
            argv.extend(["--session", session_id])
        # A paused request already holds the prompt and paired tool results.
        pending = session_id is not None and SessionStore().has_pending_request(session_id)
        if not pending:
            argv.extend(selection_args(spec.selection or ModelSelection()))
        proc = spawn_jsonl_agent(
            argv,
            spec,
            product="snow",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=not pending,
            process_cls=SnowProcess,
        )
        proc.steer_socket = spec.steer_socket
        proc.prompt_delivered = not pending
        return proc


Adapter = SnowAdapter
