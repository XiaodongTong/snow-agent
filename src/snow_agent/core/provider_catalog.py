"""Provider and model catalog fetched from models.dev.

The catalog is the authoritative source of provider and model metadata:
which providers exist, their OpenAI-compatible API base URL, the key
environment variable name and documentation link, plus per-model facts
such as reasoning support and the thinking-intensity options the provider
accepts. Nothing is bundled inside snow-agent; the JSON document is
downloaded from models.dev (MIT-licensed, refreshed daily by its
maintainers), cached under the user configuration directory and reused
offline. ``SNOW_AGENT_CATALOG_URL`` overrides the endpoint. The document is a flat
map keyed by provider id; each value is that provider's record.

A cache older than :data:`CATALOG_TTL_SECONDS` triggers one refresh
attempt; when that fails the stale cache is still served, so a temporary
network problem never blocks provider setup. Only when no cache exists
at all does loading raise ``provider_catalog_unavailable``.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import ConfigStore
from .errors import SnowError
from .logutil import log_event

CATALOG_URL_ENV = "SNOW_AGENT_CATALOG_URL"
DEFAULT_CATALOG_URL = "https://models.dev/api.json"
CATALOG_FILENAME = "provider-catalog.json"

#: Seconds a cached catalog is served without a refresh attempt.
CATALOG_TTL_SECONDS = 7 * 24 * 3600

#: HTTP timeout (seconds) for the catalog download and refresh attempts.
_CATALOG_HTTP_TIMEOUT = 30.0


@dataclass(frozen=True)
class CatalogProvider:
    """One catalog provider with a documented API endpoint."""

    id: str
    name: str
    api_base: str
    protocol: str
    env_var: str | None
    doc_url: str | None


@dataclass(frozen=True)
class CatalogModel:
    """One catalog model entry."""

    id: str
    name: str | None
    reasoning: bool
    reasoning_options: tuple[Mapping[str, Any], ...]
    tool_call: bool
    context_length: int | None
    deprecated: bool


class ProviderCatalog:
    """Read-access view over one fetched api.json document."""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self._raw = raw

    def providers(self) -> list[CatalogProvider]:
        """Every provider exposing an API base, sorted by display name."""
        out: list[CatalogProvider] = []
        for provider_id, info in self._raw.items():
            api = _provider_api(info)
            if api is None:
                continue
            out.append(_catalog_provider(str(provider_id), info, api))
        out.sort(key=lambda item: (item.name.lower(), item.id))
        return out

    def provider(self, provider_id: str) -> CatalogProvider | None:
        """The catalog provider ``provider_id``, when it exposes an API base."""
        info = self._raw.get(provider_id)
        api = _provider_api(info)
        if api is None:
            return None
        return _catalog_provider(provider_id, info, api)

    def models_for(self, provider_id: str) -> list[CatalogModel]:
        """The catalog models of ``provider_id``, sorted by model id."""
        info = self._raw.get(provider_id)
        models = info.get("models") if isinstance(info, Mapping) else None
        out: list[CatalogModel] = []
        for model_id, model in (models or {}).items():
            if not isinstance(model, Mapping):
                continue
            out.append(_catalog_model(str(model_id), model))
        out.sort(key=lambda item: item.id)
        return out


def _provider_api(info: Any) -> str | None:
    """The provider's API base, when ``info`` is a record exposing one."""
    if not isinstance(info, Mapping):
        return None
    api = info.get("api")
    return api if isinstance(api, str) and api else None


def _first_env_var(env: Any) -> str | None:
    """The key environment variable name; the catalog lists one or more."""
    if isinstance(env, str):
        return env or None
    if isinstance(env, list):
        return next((name for name in env if isinstance(name, str) and name), None)
    return None


def _catalog_provider(provider_id: str, info: Mapping[str, Any], api: str) -> CatalogProvider:
    doc = info.get("doc")
    path = urlsplit(api).path or ""
    return CatalogProvider(
        id=provider_id,
        name=str(info.get("name") or provider_id),
        api_base=api,
        protocol="anthropic" if "/anthropic" in path else "openai",
        env_var=_first_env_var(info.get("env")),
        doc_url=str(doc) if isinstance(doc, str) and doc else None,
    )


def _catalog_model(model_id: str, model: Mapping[str, Any]) -> CatalogModel:
    options = model.get("reasoning_options")
    limit = model.get("limit")
    context = limit.get("context") if isinstance(limit, Mapping) else None
    return CatalogModel(
        id=model_id,
        name=str(model["name"]) if isinstance(model.get("name"), str) and model["name"] else None,
        reasoning=bool(model.get("reasoning")),
        reasoning_options=tuple(
            option for option in options if isinstance(option, Mapping)
        ) if isinstance(options, list) else (),
        tool_call=bool(model.get("tool_call")),
        context_length=context if isinstance(context, int) else None,
        deprecated=model.get("status") == "deprecated",
    )


def catalog_cache_path() -> Path:
    """The cache file location inside the user configuration directory."""
    return ConfigStore().base_dir / CATALOG_FILENAME


def load_catalog(
    *,
    force: bool = False,
    fetch: Callable[[str], Mapping[str, Any]] | None = None,
) -> ProviderCatalog:
    """Load the provider catalog, refreshing the cache when stale.

    A fresh-enough cache is served as-is. Otherwise one download attempt
    runs (``fetch`` overrides the HTTP transport; tests inject fakes); on
    success the cache is rewritten, on failure the stale cache is served.
    With no cache at all the failure surfaces as
    ``provider_catalog_unavailable``.
    """
    cache_path = catalog_cache_path()
    cached = _read_cache(cache_path)
    if not force and cached is not None and time.time() - cached[0] < CATALOG_TTL_SECONDS:
        return ProviderCatalog(cached[1])
    url = os.environ.get(CATALOG_URL_ENV) or DEFAULT_CATALOG_URL
    try:
        raw = (fetch or _http_fetch)(url)
        _validate_document(raw)
    except Exception as err:  # noqa: BLE001 - any transport failure falls back
        if cached is not None:
            log_event("provider_catalog_stale_served", reason=type(err).__name__)
            return ProviderCatalog(cached[1])
        raise _unavailable(url, err) from err
    _write_cache(cache_path, raw)
    log_event("provider_catalog_refreshed", providers=len(raw.get("providers") or {}))
    return ProviderCatalog(raw)


def _validate_document(payload: Any) -> None:
    """Reject documents without at least one API-backed provider record."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("catalog document is not a non-empty provider mapping")
    if not any(_provider_api(info) for info in payload.values()):
        raise ValueError("catalog document lists no API-backed providers")


def _http_fetch(url: str) -> Mapping[str, Any]:
    """Download and validate the catalog document; httpx loads lazily."""
    import httpx

    with httpx.Client(timeout=_CATALOG_HTTP_TIMEOUT, follow_redirects=True) as client:
        response = client.get(url)
        response.raise_for_status()
        payload = response.json()
    _validate_document(payload)
    return payload


def _read_cache(cache_path: Path) -> tuple[float, Mapping[str, Any]] | None:
    """The cached ``(fetched_at, document)``; ``None`` when absent or broken."""
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    fetched_at = payload.get("fetched_at")
    document = payload.get("catalog")
    if not isinstance(fetched_at, (int, float)) or not isinstance(document, dict):
        return None
    return float(fetched_at), document


def _write_cache(cache_path: Path, document: Mapping[str, Any]) -> None:
    """Atomically (re)write the cache file with owner-only permissions."""
    store = ConfigStore(base_dir=cache_path.parent)
    store.ensure_layout()
    payload = json.dumps({"fetched_at": time.time(), "catalog": document}) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=CATALOG_FILENAME + ".", suffix=".tmp", dir=cache_path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cache_path)
        dir_fd = os.open(cache_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _unavailable(url: str, err: BaseException) -> SnowError:
    return SnowError(
        "provider_catalog_unavailable",
        "The provider catalog could not be downloaded and no cached copy exists.",
        next_steps=(
            "Check network reachability of the catalog endpoint and retry;"
            " the catalog is fetched once and then cached for offline use.",
            f"Point {CATALOG_URL_ENV} at a reachable mirror of the catalog"
            " when the default endpoint is not reachable.",
        ),
        details={"url": url, "reason": type(err).__name__, "detail": str(err) or None},
    )
