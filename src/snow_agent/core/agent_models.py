"""Model configuration for the built-in agent loop.

Loads a ``models.yaml`` document describing the models the agent can
select. Two sections are understood and may coexist in one file:

- ``models``: flat manual entries. Each carries a selection ``id``,
  provider, protocol, base URL, upstream ``model`` id and an
  ``api_key_file`` reference holding one plain key string.
- ``providers``: guided-setup entries. Each provider holds ``id``,
  ``protocol``, ``base_url`` and one of ``api_key`` (inline) or
  ``api_key_file``, plus the fetched ``models`` list with per-model
  metadata (``name``, ``reasoning``, ``reasoning_options``). A provider
  model's selection id is ``<provider id>/<model id>``.

Relative key paths resolve against the YAML file's directory; key files
are read lazily via :func:`read_api_key` and their contents never enter
logs, environment variables or shell commands. The default file location
reuses the ConfigStore directory rules: ``SNOW_AGENT_CONFIG_DIR`` when
set, otherwise ``~/.snow-agent``. :func:`save_provider` merges one
guided-setup provider back into the document atomically.

This module is the API over the document (load, select, describe and save
models); parsing and validating the YAML lives in
:mod:`snow_agent.core.agent_models_document`, whose ``ModelEntry`` and
validators are re-exported here for the modules that use them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .agent_models_document import (
    _CONTROL_RE,
    ModelEntry,
    _invalid,
    _key_error,
)
from .agent_models_document import _PROVIDER_ID_RE as _PROVIDER_ID_RE
from .agent_models_document import ALLOWED_PROTOCOLS as ALLOWED_PROTOCOLS
from .agent_models_document import _base_url_problem as _base_url_problem
from .agent_models_document import _parse_document as _read_document
from .agent_models_document import _resolve_key_path as _resolve_key_path
from .config import ConfigStore
from .config_yaml import atomic_write_yaml, locked_yaml
from .errors import SnowError
from .logutil import log_event
from .model_thinking import ThinkingChoice as ThinkingChoice
from .model_thinking import anthropic_output_limit, translate_thinking_params

MODELS_FILENAME = "models.yaml"


MODELS_LOCK_FILENAME = "models.lock"


@dataclass
class ModelsConfig:
    """A parsed models.yaml document."""

    entries: tuple[ModelEntry, ...]
    default_id: str | None
    config_path: Path
    saved_thinking: ThinkingChoice | None = None


_BUDGET_LEVELS = (2048, 4096, 8192, 16384)
_MANUAL_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def thinking_choices(entry: ModelEntry) -> list[ThinkingChoice]:
    """The thinking intensities ``entry`` accepts, from its reasoning options."""
    return thinking_choices_from_options(entry.reasoning_options)


def thinking_choices_from_options(
    reasoning_options: Sequence[Mapping[str, Any]] | Sequence[Any],
) -> list[ThinkingChoice]:
    """The thinking intensities a model with these reasoning options accepts.

    The list is data-driven: every option shape the catalog records
    (``effort`` values, ``toggle``, ``budget_tokens`` with a minimum)
    becomes selectable choices; models without reasoning options select
    nothing. A custom endpoint with unknown support offers manual effort
    overrides without applying one until the user picks it. Malformed
    option fields are ignored rather than crashing the caller.
    """
    out: list[ThinkingChoice] = []
    seen: set[tuple[Any, ...]] = set()
    for option in reasoning_options:
        if not isinstance(option, Mapping):
            continue
        kind = option.get("type")
        if kind in ("effort", "manual_effort"):
            raw_values = _MANUAL_EFFORTS if kind == "manual_effort" else option.get("values")
            if not isinstance(raw_values, (list, tuple)):
                continue
            for value in raw_values:
                if not isinstance(value, str) or not value or _CONTROL_RE.search(value):
                    continue
                if ("effort", value) in seen:
                    continue
                seen.add(("effort", value))
                out.append(
                    ThinkingChoice(label=f"thinking: {value}", kind="effort", effort=value)
                )
        elif kind == "toggle":
            for label, enabled in (("on", True), ("off", False)):
                if ("toggle", enabled) in seen:
                    continue
                seen.add(("toggle", enabled))
                out.append(
                    ThinkingChoice(
                        label=f"thinking: {label}", kind="toggle", enabled=enabled
                    )
                )
        elif kind == "budget_tokens":
            minimum = option.get("min")
            valid_min = (
                isinstance(minimum, int)
                and not isinstance(minimum, bool)
                and 0 < minimum <= 16384
            )
            minimum = minimum if valid_min else 1024
            levels = sorted(
                {level for level in (*_BUDGET_LEVELS, minimum) if minimum <= level <= 16384}
            )
            for level in levels:
                if ("budget", level) in seen:
                    continue
                seen.add(("budget", level))
                out.append(
                    ThinkingChoice(
                        label=f"thinking: {level} tokens",
                        kind="budget",
                        budget_tokens=level,
                    )
                )
    return out


_DEFAULT_EFFORT = "medium"


def default_thinking(entry: ModelEntry) -> ThinkingChoice | None:
    """The intensity ``entry`` runs on until the user picks another one."""
    return default_thinking_from_options(entry.reasoning_options)


def default_thinking_from_options(
    reasoning_options: Sequence[Mapping[str, Any]] | Sequence[Any],
) -> ThinkingChoice | None:
    """The intensity these options start on until the user picks another one.

    ``medium`` when the model offers it, otherwise its first choice: a
    toggle starts on and a budget at its smallest level. A model without
    reasoning options has none and sends no thinking parameters.
    """
    # Manual overrides for undocumented endpoints are never sent implicitly.
    choices = thinking_choices_from_options([
        option for option in reasoning_options
        if isinstance(option, Mapping) and option.get("type") != "manual_effort"
    ])
    for choice in choices:
        if choice.kind == "effort" and choice.effort == _DEFAULT_EFFORT:
            return choice
    return choices[0] if choices else None


def select_reasoning(entry: ModelEntry, value: str) -> ThinkingChoice:
    choices = thinking_choices(entry)
    for choice in choices:
        if choice.value == value:
            return choice
    raise SnowError(
        "invalid_reasoning",
        f"Model {entry.id!r} does not offer reasoning level {value!r}.",
        next_steps=("Use a level from 'snow-agent agent models --json' or omit --reasoning.",),
        details={"model": entry.id, "reasoning_levels": [c.value for c in choices]},
    )


def _saved_thinking(entry: ModelEntry, raw: object) -> ThinkingChoice | None:
    """Ignore a saved choice the configured default model no longer offers."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    for choice in thinking_choices(entry):
        if choice.kind != kind:
            continue
        if kind == "effort" and choice.effort == raw.get("effort"):
            return choice
        if kind == "toggle" and choice.enabled is raw.get("enabled"):
            return choice
        if kind == "budget" and choice.budget_tokens == raw.get("budget_tokens"):
            return choice
    return None


def _parse_document(text: str, config_path: Path) -> tuple[list[ModelEntry], str | None, object]:
    entries, default_id, saved = _read_document(text, config_path)
    # Validate every selectable level after applying provider and model overrides.
    for entry in entries:
        if entry.protocol != "anthropic" or (
            entry.max_tokens is None and not entry.thinking_params
        ):
            continue
        for choice in thinking_choices(entry):
            translated = translate_thinking_params(entry, (), choice)
            anthropic_output_limit(entry, translated, config_path)
    return entries, default_id, saved


def load_models_config(path: str | Path | None = None) -> ModelsConfig:
    """Load and validate the model configuration document.

    An explicit ``path`` wins; otherwise the file is looked up as
    ``models.yaml`` in the ``SNOW_AGENT_CONFIG_DIR`` directory (when set) or
    in ``~/.snow-agent``. Key files are not touched here; only metadata is
    validated so listing commands work offline.
    """
    config_path = _resolve_config_path(path)
    if not config_path.is_file():
        raise SnowError(
            "model_config_missing",
            f"No model configuration file found at {config_path}.",
            next_steps=(
                "Run 'snow-agent agent providers' and"
                " 'snow-agent agent setup --provider ID --api-key-stdin'"
                " to configure a provider non-interactively.",
                f"Create {config_path} with a top-level 'models' or 'providers' list,"
                " or pass --config PATH pointing at an existing models.yaml file.",
            ),
            details={"config_path": str(config_path)},
        )
    try:
        text = config_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as err:
        raise _invalid(
            config_path,
            f"The model configuration file {config_path} is not valid UTF-8 text.",
            "Re-save the file as UTF-8, or pass --config PATH pointing at a UTF-8 YAML file.",
        ) from err
    except OSError as err:
        raise _invalid(
            config_path,
            f"The model configuration file {config_path} could not be read.",
            "Check the file permissions, or pass --config PATH pointing at a readable file.",
        ) from err

    entries, default_id, saved = _parse_document(text, config_path)
    config = ModelsConfig(entries=tuple(entries), default_id=default_id, config_path=config_path)
    if default_id is not None and saved is not None:
        config.saved_thinking = _saved_thinking(select_model(config), saved)
    log_event(
        "agent_models_config_loaded",
        config_path=str(config_path),
        entry_count=len(config.entries),
    )
    return config


def select_model(config: ModelsConfig, model_id: str | None = None) -> ModelEntry:
    """Select one entry: explicit ``model_id`` first, then ``default_id``, then the first entry.

    Ids are matched case-sensitively and are never normalised, so
    ``MiniMax-M3.1-flash`` and ``minimax-m3.1-flash`` are different ids.
    """
    if not config.entries:
        raise SnowError(
            "model_config_empty",
            f"The model configuration {config.config_path} defines no models.",
            next_steps=(
                "Add at least one entry under the top-level 'models' or 'providers'"
                " list of the YAML file.",
            ),
            details={"config_path": str(config.config_path)},
        )
    if model_id is not None:
        for entry in config.entries:
            if entry.id == model_id:
                return entry
        available = ", ".join(entry.id for entry in config.entries)
        raise SnowError(
            "model_not_found",
            f"Model id {model_id!r} is not defined in {config.config_path};"
            f" available ids are: {available}. Ids are matched case-sensitively.",
            next_steps=(
                "Pass an existing id via --model,"
                " or change 'default_model' in the YAML to one of the ids above.",
            ),
            details={
                "requested_id": model_id,
                "available_ids": [entry.id for entry in config.entries],
            },
        )
    if config.default_id is not None:
        for entry in config.entries:
            if entry.id == config.default_id:
                return entry
    return config.entries[0]


def read_api_key(entry: ModelEntry) -> str:
    """Read the API key for ``entry`` at request time.

    Inline ``api_key`` values are used directly; otherwise the referenced
    file must contain one plain key string. Surrounding whitespace is
    stripped, but missing files, blank content or embedded newlines are
    rejected. The key is returned to the caller only: it is never logged,
    never written to the environment and never passed to a shell.
    """
    if entry.api_key is not None:
        key = entry.api_key.strip()
        if not key:
            raise _key_error(entry, entry.api_key_path, "is blank")
        if "\n" in key or "\r" in key:
            raise _key_error(entry, entry.api_key_path, "still contains a newline after trimming")
        return key
    key_path = entry.api_key_path
    try:
        raw = key_path.read_bytes()
    except FileNotFoundError as err:
        raise _key_error(entry, key_path, "does not exist") from err
    except OSError as err:
        raise _key_error(entry, key_path, "could not be read") from err
    try:
        key = raw.decode("utf-8").strip()
    except UnicodeDecodeError as err:
        raise _key_error(entry, key_path, "is not valid UTF-8 text") from err
    if not key:
        raise _key_error(entry, key_path, "is blank")
    if "\n" in key or "\r" in key:
        raise _key_error(entry, key_path, "still contains a newline after trimming")
    return key


def describe_models(config: ModelsConfig) -> list[dict[str, Any]]:
    """Return display metadata for ``snow agent models`` in configuration order.

    The dicts contain ids, provider (raw id and display name), protocol,
    upstream model id, reasoning support, the context window and the default
    flag; key file paths and key contents are never included. The flag marks
    the entry an unqualified selection would use: ``default_model`` when
    set, otherwise the first entry (the selection priority).
    """
    effective = config.default_id or (config.entries[0].id if config.entries else None)
    return [
        {
            "id": entry.id,
            "provider": entry.provider,
            "provider_name": entry.display_provider,
            "protocol": entry.protocol,
            "model": entry.model,
            "reasoning": entry.reasoning,
            "reasoning_levels": [choice.value for choice in thinking_choices(entry)],
            **(
                {"reasoning_unverified": True}
                if any(o.get("type") == "manual_effort" for o in entry.reasoning_options)
                else {}
            ),
            "default_reasoning": (
                config.saved_thinking.value
                if entry.id == config.default_id and config.saved_thinking else None
            ),
            "context_window": entry.context_window,
            "default": entry.id == effective,
        }
        for entry in config.entries
    ]


def group_by_provider(entries: Sequence[ModelEntry]) -> list[tuple[str, tuple[ModelEntry, ...]]]:
    """Keep first-seen provider order, disambiguating shared display names."""
    groups: dict[str, list[ModelEntry]] = {}
    for entry in entries:
        groups.setdefault(entry.provider, []).append(entry)
    counts = Counter(group[0].display_provider for group in groups.values())
    result = []
    for provider, group in groups.items():
        label = group[0].display_provider
        if counts[label] > 1 or label == "Favorites":
            label = f"{label} ({provider})"
        result.append((label, tuple(group)))
    return result


def save_provider(
    config_path: str | Path,
    provider: Mapping[str, Any],
    *,
    default_model: str | None = None,
) -> Path:
    """Merge one provider section into the models.yaml at ``config_path``.

    An existing provider with the same id is replaced; every other
    top-level key (including flat ``models`` entries and
    ``default_model``) is preserved. ``default_model`` is only written
    when the document has none. The write is serialised with an flock on
    ``models.lock`` and lands atomically with owner-only permissions; the
    merged document is re-validated through the normal parser before the
    rename, so a broken provider mapping never reaches the file. Returns
    the written path.
    """
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_yaml(path, MODELS_LOCK_FILENAME):
        doc: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as err:
                raise _invalid(
                    path,
                    f"The model configuration file {path} could not be parsed for merging.",
                    "Fix or remove the existing YAML file, then retry the provider setup.",
                ) from err
            if loaded is not None and not isinstance(loaded, dict):
                raise _invalid(
                    path,
                    f"The model configuration {path} must be a YAML mapping to merge into.",
                    "Restructure the file around top-level 'models' and 'providers' lists.",
                )
            doc = dict(loaded or {})
        raw_providers = doc.get("providers")
        if raw_providers is None:
            raw_providers = []
        if not isinstance(raw_providers, list):
            raise _invalid(
                path,
                f"The top-level 'providers' in {path} must be a list.",
                "Rewrite the 'providers' section as a list of provider mappings.",
            )
        provider_id = provider.get("id")
        merged = [
            item
            for item in raw_providers
            if not (isinstance(item, dict) and item.get("id") == provider_id)
        ]
        merged.append(dict(provider))
        ordered: dict[str, Any] = {}
        existing_default = doc.get("default_model")
        if isinstance(existing_default, str):
            ordered["default_model"] = existing_default
        elif default_model is not None:
            ordered["default_model"] = default_model
        for key, value in doc.items():
            if key in ("default_model", "providers"):
                continue
            ordered[key] = value
        ordered["providers"] = merged
        _repair_dangling_default(ordered, default_model)
        text = yaml.safe_dump(
            ordered, sort_keys=False, allow_unicode=True, default_flow_style=False
        )
        _parse_document(text, path)  # validate before anything touches the file
        atomic_write_yaml(path, text)
    log_event("agent_models_provider_saved", config_path=str(path), provider=str(provider_id))
    return path


def _repair_dangling_default(doc: dict[str, Any], suggested: str | None) -> None:
    """Fix a ``default_model`` whose entry disappeared from the merge.

    Re-saving a provider replaces its model list; a default pointing at a
    dropped model would fail validation and block the whole save. The
    wizard's suggestion takes over when it survives the merge, otherwise
    the field is dropped and the first entry becomes the implicit default.
    """
    default = doc.get("default_model")
    if not isinstance(default, str):
        return
    ids: set[str] = set()
    for item in doc.get("models") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.add(item["id"])
    for provider in doc.get("providers") or []:
        if not isinstance(provider, dict) or not isinstance(provider.get("id"), str):
            continue
        for model in provider.get("models") or []:
            if isinstance(model, dict) and isinstance(model.get("id"), str):
                ids.add(f"{provider['id']}/{model['id']}")
    if default in ids:
        return
    if suggested is not None and suggested in ids:
        doc["default_model"] = suggested
    else:
        doc.pop("default_model", None)
    # The saved intensity belonged to the model that just disappeared.
    doc.pop("default_thinking", None)


def _resolve_config_path(path: str | Path | None) -> Path:
    if path is not None:
        return Path(path)
    return ConfigStore().base_dir / MODELS_FILENAME
