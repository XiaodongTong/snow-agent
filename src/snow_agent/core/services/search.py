"""WebSearch provider services: the provider credentials in ``config.yaml`` under ``web_search``.

Every operation is offline; it reads and writes configuration metadata only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..errors import SnowError


def _require_provider_slug(provider_id: Any) -> None:
    """Require a provider id slug, or raise ``invalid_provider_id``."""
    from ..agent_models import _PROVIDER_ID_RE

    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        raise SnowError(
            "invalid_provider_id",
            f"The provider id {provider_id!r} must be a short slug"
            " (letters, digits, '.', '_' or '-').",
            next_steps=(
                "Use a provider id from 'snow-agent agent search list'.",
            ),
            details={"provider": provider_id},
        )


def _require_search_provider(provider_id: str) -> None:
    """Require a connected search provider id, or raise ``search_provider_unsupported``."""
    from ..search_providers import SEARCH_PROVIDERS

    _require_provider_slug(provider_id)
    if provider_id not in SEARCH_PROVIDERS:
        raise SnowError(
            "search_provider_unsupported",
            f"Search provider {provider_id!r} is not supported; supported ids are:"
            f" {', '.join(SEARCH_PROVIDERS)}.",
            next_steps=("Run 'snow-agent agent search list' to see the supported providers.",),
            details={"provider": provider_id, "supported": list(SEARCH_PROVIDERS)},
        )


def agent_search_list() -> dict[str, Any]:
    """Offline listing of the connected search providers and their configuration.

    Reads the configuration metadata only: no key content and no network.
    """
    from ..search_config import describe_search_providers, effective_default, load_search_config

    config = load_search_config(migrate=False)
    return {
        "config_path": str(config.config_path),
        "default_provider": effective_default(config),
        "providers": describe_search_providers(config),
        "unrecognized": [{"id": item} for item in config.unknown_ids],
    }


def agent_search_add(
    *,
    provider_id: str,
    api_key_stdin: str | None = None,
    api_key_file: str | None = None,
) -> dict[str, Any]:
    """Add or update one provider's credential in the web_search section of config.yaml; no network access.

    The key comes from standard input (stored inline) or from a file (stored
    as a reference to that file); it is read once and never appears in the
    result. With exactly one connected provider configured afterwards and no
    default named, that provider becomes the default.
    """
    from ..agent_models import _CONTROL_RE, _resolve_key_path
    from ..search_config import (
        SearchProviderEntry,
        describe_search_providers,
        effective_default,
        load_search_config,
        read_search_key,
        resolve_search_config_path,
        save_search_provider,
    )

    _require_search_provider(provider_id)
    if api_key_stdin is not None and api_key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )
    config_path = resolve_search_config_path()
    if api_key_file is not None:
        if (
            not isinstance(api_key_file, str)
            or not api_key_file.strip()
            or _CONTROL_RE.search(api_key_file)
        ):
            raise SnowError(
                "search_api_key_invalid",
                "The --api-key-file path must be a non-empty string without"
                " control characters.",
                next_steps=("Point --api-key-file at a readable single-line key file.",),
            )
        candidate = Path(api_key_file)
        if candidate.is_absolute():
            resolved_key_path = candidate
        elif (config_path.parent / candidate).is_file():
            resolved_key_path = (config_path.parent / candidate).resolve()
        elif candidate.is_file():
            resolved_key_path = candidate.resolve()
        else:
            resolved_key_path = _resolve_key_path(config_path, api_key_file)
        # Read the key now so a missing or malformed file fails here, before
        # the reference is saved; the content itself is not kept.
        read_search_key(SearchProviderEntry(provider_id, resolved_key_path))
        save_search_provider(config_path, provider_id, api_key_file=str(resolved_key_path))
    else:
        if api_key_stdin is None:
            raise SnowError(
                "search_api_key_invalid",
                "No API key provided on standard input.",
                next_steps=(
                    "Pipe the single-line API key on standard input with"
                    " --api-key-stdin, or pass --api-key-file PATH.",
                ),
            )
        key = api_key_stdin.strip()
        if not key:
            raise SnowError(
                "search_api_key_invalid",
                "The API key read from standard input is blank.",
                next_steps=(
                    "Pipe a non-empty single-line API key on standard input"
                    " with --api-key-stdin.",
                ),
            )
        if "\n" in key or "\r" in key or _CONTROL_RE.search(key):
            raise SnowError(
                "search_api_key_invalid",
                "The API key read from standard input must be a single-line"
                " string without control characters.",
                next_steps=(
                    "Pass a single-line API key on standard input with --api-key-stdin.",
                ),
            )
        save_search_provider(config_path, provider_id, api_key=key)
    config = load_search_config(config_path)
    return {
        "config_path": str(config_path),
        "default_provider": effective_default(config),
        "provider": next(
            item for item in describe_search_providers(config) if item["id"] == provider_id
        ),
    }


def agent_search_set_default(provider_id: str) -> dict[str, Any]:
    """Point the default at an already configured provider (offline)."""
    from ..search_config import (
        effective_default,
        load_search_config,
        resolve_search_config_path,
        set_default_search_provider,
    )

    _require_search_provider(provider_id)
    config_path = resolve_search_config_path()
    set_default_search_provider(config_path, provider_id)
    return {
        "config_path": str(config_path),
        "default_provider": effective_default(load_search_config(config_path)),
    }


def agent_search_remove(provider_id: str) -> dict[str, Any]:
    """Delete one provider entry (any configured id) and repair the default."""
    from ..search_config import remove_search_provider, resolve_search_config_path

    _require_provider_slug(provider_id)
    config_path = resolve_search_config_path()
    return {
        "config_path": str(config_path),
        **remove_search_provider(config_path, provider_id),
    }
