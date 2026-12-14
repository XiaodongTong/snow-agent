"""Per-task provider / model / reasoning selection for delegation targets.

A selection is what the caller may pin for one delegated task. Every field is
optional. Grok Build resolves a model from the versioned delegation policy and the
execution account. ZCode accepts ``--model`` and checks it against the current
plan, live entitlement and the same policy when the round starts; other
targets keep their own current model. The selection is validated at
submission, persisted as ``model-selection.json`` in the task directory and
applied by the adapter on every agent round.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError

#: Persisted next to the task input snapshot; written only when non-empty.
SELECTION_FILENAME = "model-selection.json"

#: Agents whose start argv accepts an explicit provider override.
_PROVIDER_AGENTS = frozenset({"codex", "opencode", "snow"})

#: Agents whose CLI can request the fast speed tier today.
_FAST_AGENTS = frozenset(("codex", *GROK_BUILD_NAMES))


@dataclass(frozen=True)
class ModelSelection:
    """The optional provider / model / reasoning / fast pin of one task."""

    provider: str | None = None
    model: str | None = None
    reasoning: str | None = None
    fast: bool = False

    @classmethod
    def from_params(
        cls,
        *,
        provider: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        fast: bool = False,
    ) -> ModelSelection:
        selection = cls(
            provider=_clean(provider),
            model=_clean(model),
            reasoning=_clean(reasoning),
            fast=bool(fast),
        )
        validate_structure(selection)
        return selection

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> ModelSelection:
        return cls(
            provider=payload.get("provider"),
            model=payload.get("model"),
            reasoning=payload.get("reasoning"),
            fast=bool(payload.get("fast")),
        )

    def is_empty(self) -> bool:
        return not (
            self.provider or self.model or self.reasoning or self.fast
        )

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key in ("provider", "model", "reasoning"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        if self.fast:
            payload["fast"] = True
        return payload

    def canonical(self) -> str:
        """Stable string for idempotency fingerprints; '' when empty."""
        if self.is_empty():
            return ""
        return json.dumps(self.to_json(), sort_keys=True, ensure_ascii=False)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def validate_structure(selection: ModelSelection) -> None:
    """Reject combinations that no delivered target can express.

    Device-side facts (does the model exist, is the reasoning level offered)
    are checked by the adapter against its live catalog when the round
    starts; only the target-independent structure is decided here.
    """
    for key in ("provider", "model", "reasoning"):
        value = getattr(selection, key)
        if value is not None and (not value or value.strip() != value):
            raise SnowError(
                "invalid_model_selection",
                f"The {key} value must be a non-empty string without leading"
                " or trailing whitespace.",
                next_steps=("Quote the value exactly as the agent lists it.",),
            )


def validate_for_agent(agent: str, selection: ModelSelection) -> None:
    """Structural per-target rules enforced at submission time."""
    if selection.is_empty():
        return
    if agent == "zcode" and (selection.provider or selection.reasoning or selection.fast):
        raise SnowError(
            "model_option_unsupported",
            "ZCode accepts a task-level --model only. --provider, --reasoning"
            " and --fast are not accepted.",
            next_steps=(
                "Pass --model alone, or omit it to use the account plan rules.",
                "See docs/agent-delegation-research/model-selection.md for the"
                " ZCode selection contract.",
            ),
        )
    if agent == "snow" and selection.provider and not selection.model:
        raise SnowError(
            "invalid_model_selection", "Snow needs --model when --provider is supplied.",
            next_steps=("Use the configured id from 'snow-agent delegate models --agent snow'.",),
        )
    if selection.provider and agent not in _PROVIDER_AGENTS:
        raise SnowError(
            "model_option_unsupported",
            f"Agent {agent!r} has no provider dimension; --provider is not"
            " accepted for it.",
            next_steps=(
                f"Pass --model without --provider for {agent}, or pick snow / codex /"
                " opencode when the provider matters.",
            ),
        )
    if selection.fast and agent not in _FAST_AGENTS:
        raise SnowError(
            "model_option_unsupported",
            f"Agent {agent!r} cannot request the fast speed tier; --fast is"
            " accepted for Codex and Grok Build when the target offers it.",
            next_steps=("Omit --fast (it defaults to false).",),
        )
    if agent in GROK_BUILD_NAMES and not selection.model and (
        selection.reasoning or selection.fast
    ):
        raise SnowError(
            "model_option_unsupported",
            "Grok Build requires --model with --reasoning or --fast.",
            next_steps=(
                "Pass --model with the base id from 'snow-agent delegate models"
                " --agent grok'.",
            ),
        )
    if agent in GROK_BUILD_NAMES and selection.model:
        from .delegation_model_policy import reject_cursor_submission

        reject_cursor_submission(selection)


def write_selection(task_dir: Path, selection: ModelSelection) -> None:
    """Persist the request selection; an empty selection writes nothing."""
    if selection.is_empty():
        return
    task_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = task_dir / SELECTION_FILENAME
    fd = path.open("w", encoding="utf-8")
    with fd:
        json.dump(selection.to_json(), fd, ensure_ascii=False, indent=1, sort_keys=True)
        fd.write("\n")


def list_model_label(task: dict[str, Any]) -> str | None:
    """Plain model pin for a task-list card, or None when nothing is known.

    ZCode shows the fixed selection recorded at start (``model_selection``).
    Every other agent shows the submitted request
    (``model_selection_request``). Both a model and a reasoning tier render
    as ``model (tier)``; a model alone renders the model; a tier alone
    renders ``reasoning=<tier>``.
    """
    if task.get("agent") == "zcode":
        source = task.get("model_selection")
    else:
        source = task.get("model_selection_request")
    if not isinstance(source, dict):
        return None
    model = source.get("model")
    reasoning = source.get("reasoning")
    model_text = model.strip() if isinstance(model, str) else ""
    tier = reasoning.strip() if isinstance(reasoning, str) else ""
    if model_text and tier:
        return f"{model_text} ({tier})"
    if model_text:
        return model_text
    if tier:
        return f"reasoning={tier}"
    return None


def read_selection(task_dir: Path) -> ModelSelection:
    """The persisted selection; an empty selection when absent/corrupt."""
    try:
        raw = (task_dir / SELECTION_FILENAME).read_text(encoding="utf-8")
    except OSError:
        return ModelSelection()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ModelSelection()
    if not isinstance(payload, dict):
        return ModelSelection()
    return ModelSelection.from_json(payload)
