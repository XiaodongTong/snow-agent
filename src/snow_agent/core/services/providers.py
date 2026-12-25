"""Model-provider services: the configured models, the provider catalog and
the non-interactive provider setup that discovers models and saves them."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..errors import SnowError


def agent_list_models(config_path: str | None) -> dict[str, Any]:
    """Offline listing of the configured agent models (metadata only)."""
    from ..agent_models import describe_models, load_models_config

    config = load_models_config(config_path)
    return {"models": describe_models(config), "config_path": str(config.config_path)}


def agent_list_providers(
    *,
    filter_query: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """List API-backed model providers from the models.dev catalog."""
    from ..provider_catalog import load_catalog

    catalog = load_catalog(force=refresh)
    providers = catalog.providers()
    if filter_query is not None and filter_query.strip():
        needle = filter_query.strip().lower()
        providers = [
            item
            for item in providers
            if needle in item.id.lower() or needle in item.name.lower()
        ]
    return {
        "count": len(providers),
        "providers": [
            {
                "id": item.id,
                "name": item.name,
                "protocol": item.protocol,
                "api_base": item.api_base,
                "env_var": item.env_var,
                "doc_url": item.doc_url,
            }
            for item in providers
        ],
    }


def agent_setup_provider(
    *,
    provider_id: str,
    base_url: str | None = None,
    protocol: str | None = None,
    name: str | None = None,
    default_model: str | None = None,
    config_path: str | None = None,
    api_key_stdin: str | None = None,
    api_key_file: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Non-interactive provider setup: discover models and save to models.yaml.

    The catalog provider is resolved with ``match_endpoint``: by id
    (exact first, then case-insensitive) and, when ``--base-url`` is
    given, by comparing it against the catalog API bases. A match supplies
    the endpoint default, the protocol and the per-model metadata; when
    only the base URL matches, the user's slug stays the display name.
    """
    from ..agent_models import (
        _CONTROL_RE,
        _PROVIDER_ID_RE,
        ALLOWED_PROTOCOLS,
        ModelEntry,
        _base_url_problem,
        _resolve_config_path,
        _resolve_key_path,
        load_models_config,
        read_api_key,
        save_provider,
    )
    from ..provider_catalog import load_catalog
    from ..provider_models import discover_models

    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        raise SnowError(
            "invalid_provider_id",
            f"The provider id {provider_id!r} must be a short slug"
            " (letters, digits, '.', '_' or '-').",
            next_steps=(
                "Use a slug like 'zhipu' or 'my-vllm', or run"
                " 'snow-agent agent providers' to list catalog provider ids.",
            ),
            details={"provider": provider_id},
        )
    if protocol is not None and protocol not in ALLOWED_PROTOCOLS:
        raise SnowError(
            "model_protocol_unsupported",
            f"Unsupported protocol {protocol!r}.",
            next_steps=(f"Set --protocol to one of: {', '.join(ALLOWED_PROTOCOLS)}.",),
            details={"protocol": protocol},
        )
    if name is not None and (
        not isinstance(name, str) or not name.strip() or _CONTROL_RE.search(name)
    ):
        raise SnowError(
            "model_config_invalid",
            "The --name label must be a non-empty single-line string.",
            next_steps=("Provide a single-line display name or omit --name.",),
            details={"provider": provider_id, "field": "name"},
        )
    if api_key_stdin is not None and api_key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )

    resolved_config_path = _resolve_config_path(config_path)
    key_file_value: str | None = None
    if api_key_file is not None:
        if (
            not isinstance(api_key_file, str)
            or not api_key_file.strip()
            or _CONTROL_RE.search(api_key_file)
        ):
            raise SnowError(
                "model_api_key_invalid",
                "The --api-key-file path must be a non-empty string without"
                " control characters.",
                next_steps=("Point --api-key-file at a readable single-line key file.",),
            )
        candidate = Path(api_key_file)
        if candidate.is_absolute():
            resolved_key_path = candidate
        elif (resolved_config_path.parent / candidate).is_file():
            resolved_key_path = (resolved_config_path.parent / candidate).resolve()
        elif candidate.is_file():
            resolved_key_path = candidate.resolve()
        else:
            resolved_key_path = _resolve_key_path(resolved_config_path, api_key_file)
        probe_entry = ModelEntry(
            id=f"{provider_id}/_setup",
            provider=provider_id,
            protocol=protocol or "openai",
            base_url="https://api.example.com/v1",
            model="_setup",
            api_key_path=resolved_key_path,
        )
        api_key = read_api_key(probe_entry)
        key_file_value = str(resolved_key_path)
    else:
        if api_key_stdin is None:
            raise SnowError(
                "model_api_key_invalid",
                "No API key provided on standard input.",
                next_steps=(
                    "Pipe the single-line API key on standard input with"
                    " --api-key-stdin, or pass --api-key-file PATH.",
                ),
            )
        trimmed = api_key_stdin.strip()
        if not trimmed:
            raise SnowError(
                "model_api_key_invalid",
                "The API key read from standard input is blank.",
                next_steps=(
                    "Pipe a non-empty single-line API key on standard input"
                    " with --api-key-stdin.",
                ),
            )
        if "\n" in trimmed or "\r" in trimmed or _CONTROL_RE.search(trimmed):
            raise SnowError(
                "model_api_key_invalid",
                "The API key read from standard input must be a single-line"
                " string without control characters.",
                next_steps=(
                    "Pass a single-line API key on standard input with --api-key-stdin.",
                ),
            )
        api_key = trimmed

    catalog = None
    catalog_provider = None
    catalog_models = ()
    matched_by: str | None = None
    if base_url is None:
        catalog = load_catalog()
        match = catalog.match_endpoint(provider_id)
        if match is None:
            raise SnowError(
                "provider_not_found",
                f"Provider {provider_id!r} is not in the provider catalog and"
                " no --base-url was given.",
                next_steps=(
                    "Run 'snow-agent agent providers' to list catalog provider ids,"
                    " or pass --base-url URL for a custom endpoint.",
                ),
                details={"provider": provider_id},
            )
        catalog_provider = match.provider
        matched_by = match.matched_by
        catalog_models = tuple(catalog.models_for(catalog_provider.id))
    else:
        try:
            catalog = load_catalog()
            match = catalog.match_endpoint(provider_id, base_url)
        except SnowError:
            match = None
        if match is not None:
            catalog_provider = match.provider
            matched_by = match.matched_by
            catalog_models = tuple(catalog.models_for(match.provider.id))

    effective_base_url = (
        base_url if base_url is not None else catalog_provider.api_base
    )
    problem = _base_url_problem(effective_base_url)
    if problem is not None:
        raise SnowError(
            "model_config_invalid",
            f"The 'base_url' of provider {provider_id!r} {problem}:"
            f" {effective_base_url!r}.",
            next_steps=(
                "Point --base-url at a valid HTTPS endpoint (plain http is"
                " allowed only for loopback hosts).",
            ),
            details={"provider": provider_id, "field": "base_url"},
        )
    effective_protocol = (
        protocol
        if protocol is not None
        else (catalog_provider.protocol if catalog_provider is not None else "openai")
    )
    effective_name = (
        name.strip()
        if name is not None
        else (
            catalog_provider.name
            if catalog_provider is not None and matched_by == "id"
            else provider_id
        )
    )

    discovered = asyncio.run(
        discover_models(
            protocol=effective_protocol,
            base_url=effective_base_url,
            api_key=api_key,
            catalog_models=catalog_models,
            catalog=catalog,
            catalog_provider_id=(
                catalog_provider.id if catalog_provider is not None else None
            ),
        )
    )
    if not discovered:
        raise SnowError(
            "model_list_empty",
            f"The {provider_id!r} endpoint returned no models.",
            next_steps=("Check the base URL and API key, then retry.",),
            details={"provider": provider_id},
        )

    by_id = {model.id: model for model in discovered}
    if default_model is not None:
        raw_target = (
            default_model[len(provider_id) + 1 :]
            if default_model.startswith(f"{provider_id}/")
            else default_model
        )
        if raw_target not in by_id:
            available = [f"{provider_id}/{model.id}" for model in discovered]
            raise SnowError(
                "model_not_found",
                f"Model {default_model!r} is not among the models served by"
                f" {provider_id!r}; available ids: {', '.join(available[:20])}.",
                next_steps=(
                    "Pass one of the discovered model ids to --default-model,"
                    " or omit --default-model to pick the first model.",
                ),
                details={
                    "requested_id": default_model,
                    "available_ids": available,
                },
            )
        chosen_default = f"{provider_id}/{raw_target}"
    else:
        chosen_default = f"{provider_id}/{discovered[0].id}"

    if not dry_run:
        provider_mapping: dict[str, Any] = {
            "id": provider_id,
            "protocol": effective_protocol,
            "base_url": effective_base_url,
        }
        if effective_name != provider_id:
            provider_mapping["name"] = effective_name
        if key_file_value is not None:
            provider_mapping["api_key_file"] = key_file_value
        else:
            provider_mapping["api_key"] = api_key
        provider_mapping["models"] = [
            {
                "id": model.id,
                **({"name": model.name} if model.name else {}),
                "reasoning": bool(model.reasoning),
                **(
                    {
                        "reasoning_options": [
                            dict(option) for option in model.reasoning_options
                        ]
                    }
                    if model.reasoning_options
                    else {}
                ),
            }
            for model in discovered
        ]
        saved_path = save_provider(
            resolved_config_path, provider_mapping, default_model=chosen_default
        )
        reloaded = load_models_config(saved_path)
        effective_default = reloaded.default_id or (
            reloaded.entries[0].id if reloaded.entries else chosen_default
        )
    else:
        saved_path = resolved_config_path
        effective_default = chosen_default

    return {
        "saved": not dry_run,
        "config_path": str(saved_path),
        "provider": {
            "id": provider_id,
            "name": effective_name,
            "protocol": effective_protocol,
            "base_url": effective_base_url,
        },
        "default_model": effective_default,
        "source": discovered[0].source,
        "models": [
            {
                "id": model.id,
                "selection_id": f"{provider_id}/{model.id}",
                "name": model.name,
                "reasoning": bool(model.reasoning),
                "reasoning_options": [
                    dict(option) for option in model.reasoning_options
                ],
            }
            for model in discovered
        ],
    }
