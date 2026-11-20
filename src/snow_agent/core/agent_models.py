"""Model configuration for the built-in agent loop.

Loads a ``models.yaml`` document describing the model entries the agent can
select. Each entry carries a selection ``id``, provider, protocol, base URL,
upstream ``model`` id and an ``api_key_file`` reference holding one plain key
string. Relative key paths resolve against the YAML file's directory; key
files are read lazily via :func:`read_api_key` and their contents never enter
logs, environment variables or shell commands. The default file location
reuses the ConfigStore directory rules: ``SNOW_AGENT_CONFIG_DIR`` when set,
otherwise ``~/.snow-agent``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .config import ConfigStore
from .errors import SnowError
from .logutil import log_event

MODELS_FILENAME = "models.yaml"

ALLOWED_PROTOCOLS = ("openai", "anthropic")
_REQUIRED_FIELDS = ("id", "provider", "protocol", "base_url", "model", "api_key_file")

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class ModelEntry:
    """One selectable model configuration entry."""

    id: str
    provider: str
    protocol: str
    base_url: str
    model: str
    api_key_path: Path


@dataclass
class ModelsConfig:
    """A parsed models.yaml document."""

    entries: tuple[ModelEntry, ...]
    default_id: str | None
    config_path: Path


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
                f"Create {config_path} with a top-level 'models' list (one mapping per model),"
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

    entries, default_id = _parse_document(text, config_path)
    config = ModelsConfig(entries=tuple(entries), default_id=default_id, config_path=config_path)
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
                "Add at least one entry under the top-level 'models' list of the YAML file.",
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

    The file must contain one plain key string; surrounding whitespace is
    stripped, but missing files, blank content or embedded newlines are
    rejected. The key is returned to the caller only: it is never logged,
    never written to the environment and never passed to a shell.
    """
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

    The dicts contain only ids, provider, protocol, upstream model id and the
    default flag; key file paths and key contents are never included. The flag
    marks the entry an unqualified selection would use: ``default_model`` when
    set, otherwise the first entry (the selection priority).
    """
    effective = config.default_id or (config.entries[0].id if config.entries else None)
    return [
        {
            "id": entry.id,
            "provider": entry.provider,
            "protocol": entry.protocol,
            "model": entry.model,
            "default": entry.id == effective,
        }
        for entry in config.entries
    ]


# ---- loading and validation -----------------------------------------------


def _resolve_config_path(path: str | Path | None) -> Path:
    if path is not None:
        return Path(path)
    return ConfigStore().base_dir / MODELS_FILENAME


def _parse_document(text: str, config_path: Path) -> tuple[list[ModelEntry], str | None]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise _invalid(
            config_path,
            f"The model configuration file {config_path} is not valid YAML.",
            "Fix the YAML syntax (check indentation, quoting and closed brackets),"
            " or pass --config PATH pointing at a valid file.",
        ) from err
    if not isinstance(doc, dict):
        raise _invalid(
            config_path,
            f"The model configuration {config_path} must be a YAML mapping"
            " with a top-level 'models' list.",
            "Start the file with 'models:' and indent each model entry below it.",
        )
    if doc.get("models") is None:
        raise _invalid(
            config_path,
            f"The model configuration {config_path} has no 'models' list.",
            "Add a top-level 'models' list with one mapping per model, e.g."
            " 'models: [- id: my-model, ...]'.",
        )
    models = doc["models"]
    if not isinstance(models, list):
        raise _invalid(
            config_path,
            f"The top-level 'models' in {config_path} must be a list, got {type(models).__name__}.",
            "Write each model as one '- id: ...' item of the 'models' list.",
        )
    if not models:
        raise SnowError(
            "model_config_empty",
            f"The model configuration {config_path} defines no models.",
            next_steps=(
                "Add at least one entry under the top-level 'models' list of the YAML file.",
            ),
            details={"config_path": str(config_path)},
        )

    entries: list[ModelEntry] = []
    seen_ids: dict[str, int] = {}
    for index, raw in enumerate(models):
        entry = _parse_entry(raw, index, config_path, seen_ids)
        seen_ids[entry.id] = index
        entries.append(entry)
    return entries, _parse_default_model(doc, config_path, seen_ids)


def _parse_entry(
    raw: object, index: int, config_path: Path, seen_ids: dict[str, int]
) -> ModelEntry:
    if not isinstance(raw, dict):
        raise _invalid(
            config_path,
            f"Entry {index} of the 'models' list in {config_path} must be a YAML mapping.",
            "Write the entry as '- id: ...' with the other fields indented below it.",
            entry_index=index,
        )
    values: dict[str, str] = {}
    for field_name in _REQUIRED_FIELDS:
        value = raw.get(field_name)
        if value is None and field_name not in raw:
            raise _invalid(
                config_path,
                f"Entry {index} in {config_path} is missing the required field {field_name!r}.",
                f"Add a non-empty string field {field_name!r} to entry {index}.",
                entry_index=index,
                field=field_name,
            )
        if not isinstance(value, str):
            raise _invalid(
                config_path,
                f"Field {field_name!r} of entry {index} in {config_path} must be a string,"
                f" got {type(value).__name__ if value is not None else 'null'}.",
                f"Set {field_name!r} to a non-empty plain string in entry {index}.",
                entry_index=index,
                field=field_name,
            )
        if not value or _CONTROL_RE.search(value):
            raise _invalid(
                config_path,
                f"Field {field_name!r} of entry {index} in {config_path} must be a non-empty"
                " string without control characters.",
                f"Fill in a real value for {field_name!r} in entry {index}"
                " and remove control characters.",
                entry_index=index,
                field=field_name,
            )
        values[field_name] = value

    entry_id = values["id"]
    if entry_id in seen_ids:
        raise _invalid(
            config_path,
            f"Duplicate model id {entry_id!r} in {config_path}: entries"
            f" {seen_ids[entry_id]} and {index} both use it.",
            f"Give entry {index} a unique 'id'; each entry needs its own selection id.",
            entry_index=index,
            entry_id=entry_id,
            field="id",
        )
    if values["protocol"] not in ALLOWED_PROTOCOLS:
        raise _invalid(
            config_path,
            f"Entry {index} ({entry_id!r}) in {config_path} uses unsupported protocol"
            f" {values['protocol']!r}.",
            f"Set 'protocol' of entry {index} to one of: {', '.join(ALLOWED_PROTOCOLS)}.",
            entry_index=index,
            entry_id=entry_id,
            field="protocol",
        )
    _validate_base_url(values["base_url"], config_path, index, entry_id)
    return ModelEntry(
        id=entry_id,
        provider=values["provider"],
        protocol=values["protocol"],
        base_url=values["base_url"],
        model=values["model"],
        api_key_path=_resolve_key_path(config_path, values["api_key_file"]),
    )


def _validate_base_url(value: str, config_path: Path, index: int, entry_id: str) -> None:
    problem: str
    try:
        parts = urlsplit(value)
    except ValueError:
        problem = "is not a valid URL"
    else:
        if parts.scheme != "https":
            problem = "must use the https:// scheme"
        elif not parts.hostname:
            problem = "must include a host, e.g. https://api.example.com/v1"
        else:
            return
    raise _invalid(
        config_path,
        f"The 'base_url' of entry {index} ({entry_id!r}) in {config_path} {problem}: {value!r}.",
        f"Point 'base_url' of entry {index} at a valid HTTPS endpoint,"
        " such as https://api.openai.com/v1.",
        entry_index=index,
        entry_id=entry_id,
        field="base_url",
    )


def _resolve_key_path(config_path: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = config_path.parent / path
    if not path.is_absolute():
        path = path.absolute()
    return path


def _parse_default_model(
    doc: dict[str, Any], config_path: Path, seen_ids: dict[str, int]
) -> str | None:
    raw_default = doc.get("default_model")
    if raw_default is None:
        return None
    if not isinstance(raw_default, str) or not raw_default or _CONTROL_RE.search(raw_default):
        raise _invalid(
            config_path,
            f"The top-level 'default_model' in {config_path} must be a non-empty string"
            " naming one of the model ids.",
            "Set 'default_model' to the 'id' of one entry, or remove the field.",
            field="default_model",
        )
    if raw_default not in seen_ids:
        available = ", ".join(seen_ids)
        raise _invalid(
            config_path,
            f"The top-level 'default_model' {raw_default!r} in {config_path} does not match"
            f" any model id; available ids are: {available}.",
            "Set 'default_model' to one of the available ids or remove the field.",
            field="default_model",
        )
    return raw_default


def _invalid(config_path: Path, message: str, next_step: str, **details: Any) -> SnowError:
    payload: dict[str, Any] = {"config_path": str(config_path)}
    payload.update({key: value for key, value in details.items() if value is not None})
    return SnowError(
        "model_config_invalid",
        message,
        next_steps=(next_step,),
        details=payload,
    )


def _key_error(entry: ModelEntry, key_path: Path, reason: str) -> SnowError:
    return SnowError(
        "model_api_key_invalid",
        f"The API key file {key_path} for model {entry.id!r} {reason}.",
        next_steps=(
            f"Write a single plain API key string to {key_path}, or fix 'api_key_file'"
            f" for entry {entry.id!r} in the models.yaml file.",
        ),
        details={"model_id": entry.id, "key_path": str(key_path)},
    )
