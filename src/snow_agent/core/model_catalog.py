"""Parsers and builders for delegation target model catalogs.

Each delegation target exposes its provider / model / thinking-strength
directory through a different native surface; the ``catalog()`` function in
every adapter module collects the raw data on the execution device and
normalizes it through the parsers below into one shape:

``{agent, source, source_command, provider_mode, fast_supported, providers,
default, notes}`` where ``providers`` lists ``{provider, models}`` groups and
every model entry carries ``{model, reasoning, default_reasoning, fast}`` plus
whatever pass-through identifier the target's own CLI consumes (``model`` is
always the value to hand to the target).

Parsers are pure: tests feed them recorded native output.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: Reasoning-strength suffixes that targets bake into flat model ids
#: (antigravity, cursor). Order matters only for display.
EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max", "ultra", "none")

_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)(?:-(?P<effort>" + "|".join(EFFORT_SUFFIXES) + r"))?(?P<fast>-fast)?$"
)


def split_flat_model_id(model_id: str) -> tuple[str, str | None, bool]:
    """Decompose a flat id like ``grok-4.7-high-fast`` into base/effort/fast.

    Ambiguous ids keep their full form as ``base`` (the id stays usable
    verbatim); the split is only metadata for the reasoning/fast columns.
    """
    match = _SUFFIX_RE.match(model_id)
    if not match or not match.group("base"):
        return model_id, None, False
    return (
        match.group("base"),
        match.group("effort"),
        bool(match.group("fast")),
    )


def _model_entry(
    model: str,
    *,
    reasoning: list[str] | None = None,
    default_reasoning: str | None = None,
    fast: bool = False,
    base: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"model": model, "fast": fast}
    if reasoning is not None:
        entry["reasoning"] = reasoning
    if default_reasoning is not None:
        entry["default_reasoning"] = default_reasoning
    if base is not None and base != model:
        entry["base"] = base
    return entry


# ---- codex ---------------------------------------------------------------------


def parse_codex_catalog(payload: dict[str, Any], config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``codex debug models`` JSON plus the parsed config.toml.

    The catalog is the account's model directory: one provider group, flat
    ``slug`` ids usable with ``-m``, per-model reasoning levels and the fast
    speed tier flag. The default comes from the user config, which is what
    the CLI uses when ``-m`` is omitted.
    """
    models = []
    for item in payload.get("models") or []:
        if not isinstance(item, dict) or not item.get("slug"):
            continue
        if item.get("visibility") not in (None, "list"):
            continue  # hidden entries are not selectable in the picker
        levels = [
            level.get("effort")
            for level in item.get("supported_reasoning_levels") or []
            if isinstance(level, dict) and level.get("effort")
        ]
        fast = bool(item.get("additional_speed_tiers"))
        models.append(
            _model_entry(
                str(item["slug"]),
                reasoning=levels or None,
                default_reasoning=item.get("default_reasoning_level"),
                fast=fast,
            )
        )
    config = config or {}
    default: dict[str, Any] | None = None
    if config.get("model"):
        default = {
            "provider": config.get("model_provider"),
            "model": str(config["model"]),
            "reasoning": config.get("model_reasoning_effort"),
        }
    return {
        "agent": "codex",
        "source": "cli-catalog",
        "source_command": "codex debug models",
        "provider_mode": "optional",
        "fast_supported": True,
        "providers": [{"provider": None, "models": models}],
        "default": default,
        "notes": (
            "Provider ids come from the user config's [model_providers.*]"
            " tables and are passed through with -c model_provider=...;"
            " the built-in account catalog needs none."
        ),
    }


# ---- opencode ---------------------------------------------------------------------


def parse_opencode_models_verbose(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``opencode models --verbose`` (header line + pretty JSON blocks).

    Returns ``{provider/model: {variants: [keys], ...metadata}}``. Each model
    is one ``provider/model`` header line followed by one pretty-printed JSON
    object whose opening brace is not indented, so headers are recognized by
    their ``provider/model`` shape and the block ends when the accumulated
    buffer parses completely.
    """
    entries: dict[str, dict[str, Any]] = {}
    decoder = json.JSONDecoder()
    header_re = re.compile(r"^[\w.-]+/[\w.-]+$")
    header: str | None = None
    buffer = ""

    def flush() -> None:
        nonlocal buffer
        if header is None or not buffer.strip():
            buffer = ""
            return
        try:
            data, _ = decoder.raw_decode(buffer)
            if isinstance(data, dict):
                entries[header] = data
        except json.JSONDecodeError:
            pass
        buffer = ""

    for line in text.splitlines() + [""]:
        if header_re.match(line.strip()) and not line.startswith(("Available models", "Tip:")):
            flush()
            header = line.strip()
            continue
        if header is None or not line.strip():
            continue
        buffer += line + "\n"
        try:
            data, end = decoder.raw_decode(buffer)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            entries[header] = data
        header = None
        buffer = ""
    flush()
    return entries


def parse_opencode_catalog(text: str, config_model: str | None) -> dict[str, Any]:
    """Normalize the opencode catalog; variants are the reasoning strengths.

    ``opencode run -m provider/model --variant <key>`` consumes one flat
    ``provider/model`` id plus one variant key from the model's ``variants``
    object, so a provider id is required whenever a model is specified.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for composite, data in parse_opencode_models_verbose(text).items():
        provider, _, model = composite.partition("/")
        variants = data.get("variants")
        keys = sorted(variants.keys()) if isinstance(variants, dict) else None
        groups.setdefault(provider, []).append(
            _model_entry(model, reasoning=keys)
        )
    for models in groups.values():
        models.sort(key=lambda item: item["model"])
    default: dict[str, Any] | None = None
    if config_model:
        provider, _, model = config_model.partition("/")
        default = {"provider": provider or None, "model": model}
    return {
        "agent": "opencode",
        "source": "cli-catalog",
        "source_command": "opencode models --verbose",
        "provider_mode": "required",
        "fast_supported": False,
        "providers": [
            {"provider": provider, "models": models}
            for provider, models in sorted(groups.items())
        ],
        "default": default,
        "notes": (
            "A model is selected as provider/model; the reasoning strength is"
            " the --variant key. The listing mixes the models.dev directory"
            " with credential and user-config providers, so its composition"
            " follows the device's configuration."
        ),
    }


# ---- antigravity ---------------------------------------------------------------------


def parse_antigravity_catalog(text: str) -> dict[str, Any]:
    """Normalize ``agy models`` (``id<TAB>label`` lines, effort in the id).

    Every listed id is passed to ``agy --model`` verbatim; a bare ``--effort``
    level composes with a base id on the native side, so ids keep their
    parsed ``base``/``reasoning`` metadata.
    """
    models = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line or "\t" not in line or line.endswith("..."):
            continue
        model_id = line.split("\t", 1)[0].strip()
        if not model_id or " " in model_id:
            continue
        base, effort, _fast = split_flat_model_id(model_id)
        models.append(_model_entry(model_id, reasoning=[effort] if effort else None, base=base))
    return {
        "agent": "antigravity",
        "source": "cli-catalog",
        "source_command": "agy models",
        "provider_mode": "none",
        "fast_supported": False,
        "providers": [{"provider": None, "models": models}],
        "default": None,
        "notes": (
            "The account's model picker defines the default; a bare --effort"
            " composes with a base model id on the native side."
        ),
    }


# ---- claude-code ---------------------------------------------------------------------


def claude_static_catalog(default_model: str | None) -> dict[str, Any]:
    """The verified static surface of ``claude -p`` (no headless catalog).

    ``--model`` takes the documented aliases or any full model name the
    auth backend resolves, ``--effort`` the fixed level ladder; which
    concrete models the account may use is decided by the configured auth
    backend, so nothing here claims account availability.
    """
    aliases = ["fable", "opus", "sonnet", "haiku"]
    levels = ["low", "medium", "high", "xhigh", "max"]
    return {
        "agent": "claude-code",
        "source": "static-help",
        "source_command": None,
        "provider_mode": "none",
        "fast_supported": False,
        "providers": [
            {
                "provider": None,
                "models": [
                    _model_entry(alias, reasoning=list(levels)) for alias in aliases
                ],
            }
        ],
        "default": (
            {"provider": None, "model": default_model, "reasoning": None}
            if default_model
            else None
        ),
        "notes": (
            "Full model names pass through to the configured auth backend;"
            " account-available models are not programmatically enumerable,"
            " and the result JSON of a round records the model actually used."
        ),
    }


# ---- cursor ---------------------------------------------------------------------


def parse_cursor_catalog(text: str) -> dict[str, Any]:
    """Normalize ``agent models`` (``id - label`` lines, fast/effort in ids).

    Ids are account-scoped: ``auto`` and the ``-fast`` suffixed variants are
    part of the same flat namespace, and every id passes to
    ``agent --model`` verbatim.
    """
    models = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("Available models") or " - " not in stripped:
            continue
        model_id = stripped.split(" - ", 1)[0].strip()
        if not model_id or " " in model_id:
            continue
        base, effort, fast = split_flat_model_id(model_id)
        entry = _model_entry(model_id, reasoning=[effort] if effort else None, fast=fast)
        if base != model_id:
            entry["base"] = base
        if stripped.rstrip().endswith("(current)"):
            entry["current"] = True
        models.append(entry)
    default = next(
        ({"provider": None, "model": m["model"]} for m in models if m.pop("current", False)),
        None,
    )
    return {
        "agent": "cursor",
        "source": "cli-catalog",
        "source_command": "agent models",
        "provider_mode": "none",
        "fast_supported": True,
        "providers": [{"provider": None, "models": models}],
        "default": default,
        "notes": (
            "Ids are account-scoped; reasoning strength and the fast speed"
            " tier are suffixes of the flat id. Bracket overrides"
            " (model[effort=...,fast=...]) were rejected for this account's"
            " ids; Snow composes the suffixed id instead."
        ),
    }


# ---- zcode ---------------------------------------------------------------------


def zcode_catalog() -> dict[str, Any]:
    """ZCode has no stable headless catalog; its adapter pins per-task models.

    The native CLI takes no ``--model`` argument; the account entitlement
    surfaces (provider rules, plan balance capabilities, session receipt)
    need Desktop state and are documented in the model-selection research.
    """
    return {
        "agent": "zcode",
        "source": "unavailable",
        "source_command": None,
        "provider_mode": "none",
        "fast_supported": False,
        "providers": [],
        "default": None,
        "notes": (
            "ZCode pins each task's model and reasoning level through its"
            " account plans; task-level selection options are rejected."
            " See docs/agent-delegation-research/model-selection.md."
        ),
    }
