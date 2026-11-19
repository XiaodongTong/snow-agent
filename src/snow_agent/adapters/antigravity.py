"""Google Antigravity CLI (``agy``) adapter for delegated execution.

Launch contract (research-verified on 1.5.3, re-smoked on 1.5.9):
``agy --dangerously-skip-permissions --output-format stream-json -p <prompt>``
with the prompt as an argv value — ``--print`` never reads plain stdin. The
first ``init`` event carries ``conversation_id`` at the top level (1.5.3 also
accepted ``init.conversation_id``; 1.5.9 only emits the top-level key), and
resume appends ``--conversation <id>``. Unattended authorization is only
verified to work with ``--dangerously-skip-permissions`` (fine-grained allow
rules were measured broken in headless 1.5.3), so tasks must target a
dedicated sandbox repository — that boundary is operational, documented in
the CLI usage guide, and enforced nowhere in code. Cancellation sends SIGINT
first (agy reports ``finished_reason: interrupted``), then escalates; the
signal must reach the real agy PID/group, never a ``timeout`` wrapper.
``status=SUCCESS`` only means the turn ended; business success is decided by
the workflow core.
"""

from __future__ import annotations

import re
import signal

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ..core.model_catalog import parse_antigravity_catalog, split_flat_model_id
from ..core.model_selection import ModelSelection
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "antigravity"
MINIMUM_VERSION = (1, 5, 3)
STOP_SEQUENCE = ((signal.SIGINT, 10.0), (signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0))
_BASE_ARGV = ("--dangerously-skip-permissions", "--output-format", "stream-json")
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def catalog() -> dict:
    """The account's model directory (``agy models``); effort rides in the id.

    Raises ``agent_catalog_unavailable`` when the listing cannot be read;
    validators treat that as pass-through.
    """
    binary, reason = probe_binary("agy")
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot read the antigravity model catalog: {reason}.",
            next_steps=("Install the Antigravity CLI or add it to PATH on this device.",),
        )
    raw = run_probe([binary, "models"], timeout_s=60.0)
    if raw.returncode != 0:
        raise SnowError(
            "agent_catalog_unavailable",
            f"agy models exited {raw.returncode}.",
            next_steps=(raw.stderr.strip()[-400:] or "Check the agy login on this device.",),
        )
    parsed = parse_antigravity_catalog(raw.stdout)
    if not parsed["providers"][0]["models"]:
        raise SnowError(
            "agent_catalog_unavailable",
            "agy models returned no parsable model entries.",
            next_steps=("Run 'agy models' on this device and check its output.",),
        )
    return parsed


def _resolved_selection(selection: ModelSelection) -> tuple[str | None, str | None]:
    """Resolve (model id, effort flag) from a selection, rejecting conflicts.

    ``agy --model`` consumes suffixed ids (``gemini-3.8-flash-low``) and a
    bare ``--effort`` composes with a base id natively; combining a
    suffixed id with a different ``--effort`` has no verified precedence,
    so it is rejected instead of guessed.
    """
    model = selection.model
    if selection.reasoning and selection.reasoning not in _EFFORT_LEVELS:
        raise _invalid(
            selection,
            f"reasoning {selection.reasoning!r} is not one of"
            f" {', '.join(_EFFORT_LEVELS)}",
        )
    base, effort, _fast = split_flat_model_id(model) if model else (None, None, False)
    if model and effort and selection.reasoning and selection.reasoning != effort:
        raise _invalid(
            selection,
            f"model {model!r} already pins effort {effort!r}; pass the base id"
            f" {base!r} with --reasoning to change it",
        )
    return model, selection.reasoning


def validate_selection(selection: ModelSelection) -> None:
    """Check the selected id against the live catalog when it is readable."""
    if selection.is_empty() or not selection.model:
        _resolved_selection(selection)  # still enforce the effort ladder
        return
    try:
        data = catalog()
    except SnowError:
        _resolved_selection(selection)
        return
    model, _effort = _resolved_selection(selection)
    ids = {entry["model"] for entry in data["providers"][0]["models"]}
    if model not in ids:
        raise _invalid(selection, f"model {model!r} is not in the catalog")


def _invalid(selection: ModelSelection, why: str) -> SnowError:
    return SnowError(
        "agent_model_invalid",
        f"The antigravity model selection was rejected: {why}.",
        next_steps=(
            "Run 'snow-agent delegate models --agent antigravity' for the"
            " model ids this device's account offers.",
        ),
        details=selection.to_json(),
    )


def selection_args(selection: ModelSelection) -> list[str]:
    """``--model <id>`` plus ``--effort <level>`` when selected."""
    model, effort = _resolved_selection(selection)
    argv: list[str] = []
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    return argv


def _version_supported(version: str) -> tuple[bool, str]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    triple = tuple(int(part) for part in match.groups())
    if triple >= MINIMUM_VERSION:
        return True, ""
    dots = ".".join(str(part) for part in triple)
    return (
        False,
        f"version {dots} is below the required minimum 1.5.3 (1.1.x writes files"
        " outside the working directory)",
    )


def probe() -> ProbeResult:
    """Check binary, minimum version and cached credentials (``agy models``)."""
    result = ProbeResult(agent=AGENT_NAME, available=True)
    binary, reason = probe_binary("agy")
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary})
    try:
        version = run_probe([binary, "--version"]).stdout
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        result.available = False
        reason = f"agy --version failed: {err}"
        result.unavailable_reason = reason
        result.checks.append({"name": "version", "result": "fail", "detail": reason})
        return result
    ok, detail = _version_supported(version)
    result.checks.append(
        {"name": "version", "result": "pass" if ok else "fail", "detail": detail or version.strip()}
    )
    if not ok:
        result.available = False
        result.unavailable_reason = detail
        return result
    try:
        models = run_probe([binary, "models"], timeout_s=60.0)
        authenticated = models.returncode == 0 and bool(models.stdout.strip())
        detail = "cached credentials available" if authenticated else (
            (models.stderr or models.stdout).strip()[-400:] or "agy models returned no models"
        )
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        authenticated = False
        detail = f"agy models failed: {err}"
    result.checks.append(
        {"name": "login", "result": "pass" if authenticated else "fail", "detail": detail}
    )
    if not authenticated:
        result.available = False
        result.unavailable_reason = (
            "agy has no usable cached credentials; run 'agy' interactively once to"
            " log in on this device (headless mode cannot log in)"
        )
    return result


class AntigravityProcess(JsonlProcess):
    """One ``agy -p`` round: conversation_id from init/step/result events."""

    def _handle_event(self, event: dict) -> None:
        kind = event.get("event")
        session_id = event.get("conversation_id")
        if not isinstance(session_id, str) or not session_id:
            payload = event.get(kind) if isinstance(event.get(kind), dict) else {}
            session_id = payload.get("conversation_id") if isinstance(payload, dict) else None
        if isinstance(session_id, str) and session_id:
            self.session_id = session_id


class AntigravityAdapter:
    """Launch and resume Antigravity CLI rounds with the verified argument set."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        binary, reason = probe_binary("agy")
        if binary is None:
            raise SnowError(
                "agent_binary_missing",
                f"Cannot start agy: {reason}.",
                next_steps=("Install the Antigravity CLI or add it to PATH on this device.",),
            )
        return binary

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> AntigravityProcess:
        return spawn_jsonl_agent(
            argv,
            spec,
            product="agy",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=False,
            process_cls=AntigravityProcess,
        )

    def start(self, spec: AgentStartSpec) -> AntigravityProcess:
        """Fresh conversation: prompt as the ``-p`` argv value."""
        binary = self._resolve_binary()
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        return self._spawn(
            [binary, *_BASE_ARGV, *selection_args(selection), "-p", spec.prompt], spec
        )

    def resume(self, session_id: str, spec: AgentStartSpec) -> AntigravityProcess:
        """Continue the same conversation with ``--conversation <id>``."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native conversation id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        binary = self._resolve_binary()
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        return self._spawn(
            [
                binary,
                *_BASE_ARGV,
                "--conversation",
                session_id,
                *selection_args(selection),
                "-p",
                spec.prompt,
            ],
            spec,
        )


Adapter = AntigravityAdapter
