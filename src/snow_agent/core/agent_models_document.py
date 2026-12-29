"""Parsing and validation of the ``models.yaml`` document.

Turns the YAML mapping into :class:`ModelEntry` records for both sections —
the flat ``models`` entries and the guided-setup ``providers`` (the document
format is described in :mod:`snow_agent.core.agent_models`). This covers the
inherited headers and thinking-parameter rules, the endpoint and key-path
checks and the ``default_model`` reference; every violation raises one
structured ``SnowError`` naming the offending field. The loading, selection
and saving API stays in ``agent_models``, which imports and re-exports
``ModelEntry`` and the validators other modules use.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .errors import SnowError

ALLOWED_PROTOCOLS = ("openai", "anthropic")


_REQUIRED_FIELDS = ("id", "provider", "protocol", "base_url", "model", "api_key_file")


_PROVIDER_REQUIRED_FIELDS = ("id", "protocol", "base_url")


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class ModelEntry:
    """One selectable model configuration entry."""

    id: str
    provider: str
    protocol: str
    base_url: str
    model: str
    api_key_path: Path
    provider_name: str | None = None
    api_key: str | None = None
    reasoning: bool = False
    reasoning_options: tuple[Mapping[str, Any], ...] = ()
    thinking_params: Mapping[str, Any] | None = None
    headers: Mapping[str, str] | None = None
    #: Context window in tokens from models.yaml (or the guided setup);
    #: ``None`` falls back to the local catalog cache at request time.
    context_window: int | None = None
    max_tokens: int | None = None

    @property
    def display_provider(self) -> str:
        """The provider label shown to users: display name or raw id."""
        return self.provider_name or self.provider


def _parse_document(text: str, config_path: Path) -> tuple[list[ModelEntry], str | None, object]:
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
            " with top-level 'models' or 'providers' lists.",
            "Start the file with 'models:' or 'providers:' and indent each entry below it.",
        )
    raw_models = doc.get("models")
    raw_providers = doc.get("providers")
    if raw_models is None and raw_providers is None:
        raise _invalid(
            config_path,
            f"The model configuration {config_path} has no 'models' or 'providers' list.",
            "Add a top-level 'models' list (one mapping per model) or a 'providers'"
            " list (one mapping per provider); both may coexist.",
        )
    if raw_models is not None and not isinstance(raw_models, list):
        raise _invalid(
            config_path,
            f"The top-level 'models' in {config_path} must be a list, got"
            f" {type(raw_models).__name__}.",
            "Write each model as one '- id: ...' item of the 'models' list.",
        )
    if raw_providers is not None and not isinstance(raw_providers, list):
        raise _invalid(
            config_path,
            f"The top-level 'providers' in {config_path} must be a list, got"
            f" {type(raw_providers).__name__}.",
            "Write each provider as one '- id: ...' item of the 'providers' list.",
        )

    entries: list[ModelEntry] = []
    seen_ids: dict[str, int] = {}
    for index, raw in enumerate(raw_models or []):
        entry = _parse_entry(raw, index, config_path, seen_ids)
        seen_ids[entry.id] = index
        entries.append(entry)
    for index, raw in enumerate(raw_providers or []):
        provider_entries = _parse_provider(raw, index, config_path, seen_ids)
        for entry in provider_entries:
            seen_ids[entry.id] = len(entries)
            entries.append(entry)
    if not entries:
        raise SnowError(
            "model_config_empty",
            f"The model configuration {config_path} defines no models.",
            next_steps=(
                "Add at least one entry under the top-level 'models' or 'providers'"
                " list of the YAML file.",
            ),
            details={"config_path": str(config_path)},
        )
    return entries, _parse_default_model(doc, config_path, seen_ids), doc.get("default_thinking")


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
    _require_base_url(values["base_url"], config_path, f"Entry {index} ({entry_id!r})")
    where = f"entry {index} ({entry_id!r})"
    reasoning, options = _parse_reasoning_fields(
        raw, config_path, where, entry_index=index, entry_id=entry_id
    )
    thinking_params = _parse_thinking_params(
        raw, config_path, where, entry_index=index, entry_id=entry_id
    )
    headers = _parse_headers(
        raw, config_path, where, entry_index=index, entry_id=entry_id
    )
    limits = _parse_token_limits(
        raw, config_path, where, entry_index=index, entry_id=entry_id
    )
    return ModelEntry(
        id=entry_id,
        provider=values["provider"],
        protocol=values["protocol"],
        base_url=values["base_url"],
        model=values["model"],
        api_key_path=_resolve_key_path(config_path, values["api_key_file"]),
        reasoning=reasoning,
        reasoning_options=options,
        thinking_params=thinking_params,
        headers=headers,
        **limits,
    )


def _parse_provider(
    raw: object,
    index: int,
    config_path: Path,
    seen_ids: dict[str, int],
) -> list[ModelEntry]:
    """Parse one ``providers`` section mapping into its model entries."""
    if not isinstance(raw, dict):
        raise _invalid(
            config_path,
            f"Entry {index} of the 'providers' list in {config_path} must be a YAML mapping.",
            "Write the provider as '- id: ...' with the other fields indented below it.",
            provider_index=index,
        )
    values: dict[str, str] = {}
    for field_name in _PROVIDER_REQUIRED_FIELDS:
        value = raw.get(field_name)
        if not isinstance(value, str) or not value or _CONTROL_RE.search(value):
            raise _invalid(
                config_path,
                f"Field {field_name!r} of provider {index} in {config_path} must be a"
                " non-empty string without control characters.",
                f"Set {field_name!r} to a non-empty plain string in provider {index}.",
                provider_index=index,
                field=field_name,
            )
        values[field_name] = value
    provider_id = values["id"]
    if _PROVIDER_ID_RE.match(provider_id) is None:
        raise _invalid(
            config_path,
            f"The 'id' of provider {index} in {config_path} must be a short slug"
            f" (letters, digits, '.', '_' or '-'), got {provider_id!r}.",
            "Use a slug like 'zhipu' or 'my-vllm'; provider model ids are namespaced"
            " as '<provider id>/<model id>'.",
            provider_index=index,
            field="id",
        )
    if values["protocol"] not in ALLOWED_PROTOCOLS:
        raise _invalid(
            config_path,
            f"Provider {index} ({provider_id!r}) in {config_path} uses unsupported"
            f" protocol {values['protocol']!r}.",
            f"Set 'protocol' of provider {index} to one of: {', '.join(ALLOWED_PROTOCOLS)}.",
            provider_index=index,
            field="protocol",
        )
    _require_base_url(values["base_url"], config_path, f"Provider {index} ({provider_id!r})")

    name = raw.get("name")
    if name is not None and (not isinstance(name, str) or not name or _CONTROL_RE.search(name)):
        raise _invalid(
            config_path,
            f"The 'name' of provider {index} ({provider_id!r}) in {config_path} must be a"
            " non-empty string without control characters.",
            "Set 'name' to a display label, or remove the field.",
            provider_index=index,
            field="name",
        )
    has_inline_key = "api_key" in raw and raw.get("api_key") is not None
    has_key_file = "api_key_file" in raw and raw.get("api_key_file") is not None
    if has_inline_key and has_key_file:
        raise _invalid(
            config_path,
            f"Provider {index} ({provider_id!r}) in {config_path} sets both 'api_key' and"
            " 'api_key_file'.",
            "Keep exactly one of the two; inline keys win nothing over key files.",
            provider_index=index,
            field="api_key",
        )
    if not has_inline_key and not has_key_file:
        raise _invalid(
            config_path,
            f"Provider {index} ({provider_id!r}) in {config_path} has neither 'api_key' nor"
            " 'api_key_file'.",
            "Add 'api_key: <key>' or 'api_key_file: <path>' to the provider mapping.",
            provider_index=index,
            field="api_key",
        )
    inline_key: str | None = None
    key_path: Path
    if has_inline_key:
        inline_key = raw.get("api_key")
        if not isinstance(inline_key, str) or not inline_key or _CONTROL_RE.search(inline_key):
            raise _invalid(
                config_path,
                f"The 'api_key' of provider {index} ({provider_id!r}) in {config_path} must"
                " be a single-line non-empty string.",
                "Set 'api_key' to the provider key, or switch to 'api_key_file'.",
                provider_index=index,
                field="api_key",
            )
        # Inline keys live inside models.yaml itself: pointing the sensitive
        # path at the document keeps the workspace tools from reading the key.
        key_path = config_path
    else:
        key_file = raw.get("api_key_file")
        if (
            not isinstance(key_file, str)
            or not key_file
            or _CONTROL_RE.search(key_file)
        ):
            raise _invalid(
                config_path,
                f"The 'api_key_file' of provider {index} ({provider_id!r}) in {config_path}"
                " must be a non-empty path string without control characters.",
                "Set 'api_key_file' to a relative or absolute path holding the key.",
                provider_index=index,
                field="api_key_file",
            )
        key_path = _resolve_key_path(config_path, key_file)

    models = raw.get("models")
    if not isinstance(models, list) or not models:
        raise _invalid(
            config_path,
            f"Provider {index} ({provider_id!r}) in {config_path} has no 'models' list.",
            "Add the fetched models as one '- id: <upstream model id>' item each,"
            " or run the guided setup again.",
            provider_index=index,
            field="models",
        )
    provider_where = f"provider {index} ({provider_id!r})"
    provider_thinking = _parse_thinking_params(
        raw, config_path, provider_where, provider_index=index
    )
    provider_headers = _parse_headers(
        raw, config_path, provider_where, provider_index=index
    )
    entries: list[ModelEntry] = []
    seen_model_ids: set[str] = set()
    for model_index, model_raw in enumerate(models):
        entry_id, model_values = _parse_provider_model(
            model_raw, model_index, config_path, index, provider_id
        )
        if entry_id in seen_ids:
            raise _invalid(
                config_path,
                f"Duplicate model id {entry_id!r} in {config_path}: it collides with an"
                " existing entry id.",
                f"Rename the model id of provider {provider_id!r} entry {model_index}"
                " or the conflicting entry.",
                provider_index=index,
                entry_id=entry_id,
                field="id",
            )
        if model_values["id"] in seen_model_ids:
            raise _invalid(
                config_path,
                f"Duplicate model id {model_values['id']!r} inside provider"
                f" {provider_id!r} in {config_path}.",
                "Give each model of the provider a unique 'id'.",
                provider_index=index,
                field="id",
            )
        seen_model_ids.add(model_values["id"])
        entries.append(
            ModelEntry(
                id=entry_id,
                provider=provider_id,
                protocol=values["protocol"],
                base_url=values["base_url"],
                model=model_values["id"],
                api_key_path=key_path,
                provider_name=name,
                api_key=inline_key,
                reasoning=model_values["reasoning"],
                reasoning_options=model_values["reasoning_options"],
                thinking_params=_merge_thinking_params(
                    provider_thinking, model_values["thinking_params"]
                ),
                headers=_merge_headers(provider_headers, model_values["headers"]),
                context_window=model_values["context_window"],
                max_tokens=model_values["max_tokens"],
            )
        )
    return entries


def _parse_provider_model(
    raw: object,
    model_index: int,
    config_path: Path,
    provider_index: int,
    provider_id: str,
) -> tuple[str, dict[str, Any]]:
    """Parse one provider model mapping; returns ``(entry id, values)``."""
    if not isinstance(raw, dict):
        raise _invalid(
            config_path,
            f"Model {model_index} of provider {provider_index} ({provider_id!r}) in"
            f" {config_path} must be a YAML mapping.",
            "Write the model as '- id: <upstream model id>'.",
            provider_index=provider_index,
            model_index=model_index,
        )
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id or _CONTROL_RE.search(model_id):
        raise _invalid(
            config_path,
            f"The 'id' of model {model_index} in provider {provider_id!r} in {config_path}"
            " must be a non-empty string without control characters.",
            f"Set the 'id' of model {model_index} to the upstream model id the provider"
            " expects, e.g. 'glm-4.7'.",
            provider_index=provider_index,
            model_index=model_index,
            field="id",
        )
    name = raw.get("name")
    if name is not None and (not isinstance(name, str) or not name or _CONTROL_RE.search(name)):
        raise _invalid(
            config_path,
            f"The 'name' of model {model_id!r} in provider {provider_id!r} in {config_path}"
            " must be a non-empty string without control characters.",
            "Set 'name' to a display label, or remove the field.",
            provider_index=provider_index,
            model_index=model_index,
            field="name",
        )
    where = f"model {model_id!r} in provider {provider_id!r}"
    reasoning, options = _parse_reasoning_fields(
        raw,
        config_path,
        where,
        provider_index=provider_index,
        model_index=model_index,
    )
    thinking_params = _parse_thinking_params(
        raw,
        config_path,
        where,
        provider_index=provider_index,
        model_index=model_index,
    )
    headers = _parse_headers(
        raw,
        config_path,
        where,
        provider_index=provider_index,
        model_index=model_index,
    )
    limits = _parse_token_limits(
        raw,
        config_path,
        where,
        provider_index=provider_index,
        model_index=model_index,
    )
    return f"{provider_id}/{model_id}", {
        "id": model_id,
        "reasoning": reasoning,
        "reasoning_options": options,
        "thinking_params": thinking_params,
        "headers": headers,
        **limits,
    }


def _parse_token_limits(
    raw: Mapping[str, Any],
    config_path: Path,
    where: str,
    **details: Any,
) -> dict[str, int | None]:
    limits = {}
    for field in ("context_window", "max_tokens"):
        value = raw.get(field)
        if field not in raw or (field == "context_window" and value is None):
            limits[field] = None
        elif type(value) is int and value > 0:
            limits[field] = value
        else:
            raise _invalid(
                config_path,
                f"The {field!r} of {where} in {config_path} must be a positive integer"
                f" (tokens), got {type(value).__name__}.",
                f"Set {field!r} to a positive token count or remove the field.",
                field=field,
                **details,
            )
    return limits


def _parse_reasoning_fields(
    raw: Mapping[str, Any],
    config_path: Path,
    where: str,
    **details: Any,
) -> tuple[bool, tuple[Mapping[str, Any], ...]]:
    reasoning = raw.get("reasoning", False)
    if not isinstance(reasoning, bool):
        raise _invalid(
            config_path,
            f"The 'reasoning' flag of {where} in {config_path} must be a boolean.",
            "Set 'reasoning' to true or false, or remove the field.",
            field="reasoning",
            **details,
        )
    options = raw.get("reasoning_options")
    if options is not None:
        if not isinstance(options, list) or not all(
            isinstance(option, dict) for option in options
        ):
            raise _invalid(
                config_path,
                f"The 'reasoning_options' of {where} in {config_path} must be a list of mappings.",
                "Copy the reasoning options from the provider catalog, or remove the field.",
                field="reasoning_options",
                **details,
            )
        options = tuple(options)
    else:
        options = ()
    return reasoning, options


_THINKING_PARAM_KEYS = frozenset({"mode", "effort", "toggle", "budget", "budget_tokens"})


def _parse_thinking_params(
    raw: Mapping[str, Any],
    config_path: Path,
    where: str,
    **details: Any,
) -> dict[str, Any] | None:
    """Validate an optional ``thinking_params`` mapping or mode name."""
    if "thinking_params" not in raw or raw.get("thinking_params") is None:
        return None
    value = raw.get("thinking_params")
    if isinstance(value, str):
        if not value or _CONTROL_RE.search(value):
            raise _invalid(
                config_path,
                f"The 'thinking_params' of {where} in {config_path} must be a"
                " non-empty mode name or a mapping.",
                "Set 'thinking_params' to a mode name (e.g. 'thinking_type' or"
                " 'enable_thinking') or a mapping of kind overrides.",
                field="thinking_params",
                **details,
            )
        return {"mode": value}
    if not isinstance(value, dict):
        raise _invalid(
            config_path,
            f"The 'thinking_params' of {where} in {config_path} must be a mapping"
            " or mode name.",
            "Write 'thinking_params' as a mapping of 'mode', 'effort', 'toggle'"
            " or 'budget' rules.",
            field="thinking_params",
            **details,
        )
    unknown = set(value) - _THINKING_PARAM_KEYS
    if unknown:
        bad = ", ".join(sorted(str(k) for k in unknown))
        raise _invalid(
            config_path,
            f"The 'thinking_params' of {where} in {config_path} contains unknown"
            f" keys: {bad}.",
            "Use only 'mode', 'effort', 'toggle' and 'budget' inside 'thinking_params'.",
            field="thinking_params",
            **details,
        )
    out: dict[str, Any] = {}
    if "mode" in value and value["mode"] is not None:
        mode = value["mode"]
        if not isinstance(mode, str) or not mode or _CONTROL_RE.search(mode):
            raise _invalid(
                config_path,
                f"The 'thinking_params.mode' of {where} in {config_path} must be a"
                " non-empty string.",
                "Set 'mode' to a built-in translation mode name, or remove it.",
                field="thinking_params",
                **details,
            )
        out["mode"] = mode
    for key in ("effort", "toggle", "budget", "budget_tokens"):
        if key not in value:
            continue
        target_key = "budget" if key == "budget_tokens" else key
        rule = value[key]
        out[target_key] = _validate_thinking_rule(
            rule, target_key, config_path, where, **details
        )
    return out


def _validate_thinking_rule(
    rule: Any,
    kind: str,
    config_path: Path,
    where: str,
    **details: Any,
) -> Any:
    if rule is None or rule is False:
        return None
    if isinstance(rule, str):
        if not rule or _CONTROL_RE.search(rule):
            raise _invalid(
                config_path,
                f"The 'thinking_params.{kind}' of {where} in {config_path} must be a"
                " non-empty parameter name.",
                f"Set 'thinking_params.{kind}' to a parameter name or rule mapping.",
                field="thinking_params",
                **details,
            )
        return {"param": rule}
    if isinstance(rule, dict):
        param = rule.get("param")
        if param is not None and (
            not isinstance(param, str) or not param or _CONTROL_RE.search(param)
        ):
            raise _invalid(
                config_path,
                f"The 'thinking_params.{kind}.param' of {where} in {config_path} must"
                " be a non-empty parameter name.",
                f"Set 'thinking_params.{kind}.param' to a valid parameter path.",
                field="thinking_params",
                **details,
            )
        if param is None and kind != "toggle" and not isinstance(rule.get("template"), dict):
            raise _invalid(
                config_path,
                f"The 'thinking_params.{kind}' mapping of {where} in {config_path}"
                " must specify 'param' or 'template'.",
                f"Add 'param: <name>' to 'thinking_params.{kind}'.",
                field="thinking_params",
                **details,
            )
        if (
            param is None
            and kind == "toggle"
            and "on" not in rule
            and "off" not in rule
            and True not in rule
            and False not in rule
        ):
            raise _invalid(
                config_path,
                f"The 'thinking_params.toggle' mapping of {where} in {config_path}"
                " must specify 'param' or 'on'/'off' payloads.",
                "Add 'param: <name>' or 'on'/'off' mappings to 'thinking_params.toggle'.",
                field="thinking_params",
                **details,
            )
        normalized = dict(rule)
        if True in normalized and "on" not in normalized:
            normalized["on"] = normalized.pop(True)
        if False in normalized and "off" not in normalized:
            normalized["off"] = normalized.pop(False)
        return normalized
    raise _invalid(
        config_path,
        f"The 'thinking_params.{kind}' of {where} in {config_path} must be a"
        " string parameter name, a mapping or null.",
        f"Set 'thinking_params.{kind}' to a parameter name or rule mapping.",
        field="thinking_params",
        **details,
    )


def _merge_thinking_params(
    base: Mapping[str, Any] | None,
    override: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    if base is None:
        return override
    if override is None:
        return base
    merged = dict(base)
    merged.update(override)
    return merged


def _parse_headers(
    raw: Mapping[str, Any],
    config_path: Path,
    where: str,
    **details: Any,
) -> dict[str, str] | None:
    """Validate an optional ``headers`` mapping of custom HTTP headers."""
    if "headers" not in raw or raw.get("headers") is None:
        return None
    headers = raw.get("headers")
    if not isinstance(headers, dict):
        raise _invalid(
            config_path,
            f"The 'headers' of {where} in {config_path} must be a YAML mapping"
            " of header names to string values.",
            "Write 'headers' as a mapping, e.g. 'anthropic-version: \"2023-06-01\"'.",
            field="headers",
            **details,
        )
    out: dict[str, str] = {}
    for key, val in headers.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or _CONTROL_RE.search(key)
            or not isinstance(val, str)
            or not val
            or _CONTROL_RE.search(val)
        ):
            raise _invalid(
                config_path,
                f"Every entry in 'headers' of {where} in {config_path} must map a"
                " non-empty header name to a single-line string value.",
                "Use plain single-line strings for header names and values.",
                field="headers",
                **details,
            )
        out[key.strip()] = val
    return out


def _merge_headers(
    base: Mapping[str, str] | None,
    override: Mapping[str, str] | None,
) -> Mapping[str, str] | None:
    if base is None:
        return override
    if override is None:
        return base
    merged = dict(base)
    merged.update(override)
    return merged


def _require_base_url(value: str, config_path: Path, where: str) -> None:
    problem = _base_url_problem(value)
    if problem is None:
        return
    raise _invalid(
        config_path,
        f"The 'base_url' of {where} in {config_path} {problem}: {value!r}.",
        "Point 'base_url' at a valid HTTPS endpoint, such as"
        " https://api.openai.com/v1; plain http is accepted only for loopback"
        " hosts (e.g. http://127.0.0.1:11434/v1).",
    )


def _base_url_problem(value: str) -> str | None:
    """Why ``value`` is not an acceptable base URL; ``None`` when acceptable."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return "is not a valid URL"
    host = parts.hostname
    if parts.scheme == "https":
        if not host:
            return "must include a host, e.g. https://api.example.com/v1"
        return None
    if parts.scheme == "http":
        if not host:
            return "must include a host, e.g. http://127.0.0.1:11434/v1"
        if not _is_loopback_host(host):
            return "must use the https:// scheme (plain http is only allowed for loopback hosts)"
        return None
    return "must use the https:// scheme"


def _is_loopback_host(host: str) -> bool:
    name = host.strip("[]").lower()
    if name == "localhost" or name.endswith(".localhost") or name == "::1":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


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
        f"The API key of model {entry.id!r} {reason}.",
        next_steps=(
            f"Fix the inline 'api_key' or the key file {key_path} named by model"
            f" {entry.id!r} in the models.yaml file.",
        ),
        details={"model_id": entry.id, "key_path": str(key_path)},
    )
