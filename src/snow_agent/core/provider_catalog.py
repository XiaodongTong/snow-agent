"""Provider and model catalog fetched from models.dev.

The catalog is the authoritative source of provider and model metadata:
which providers exist, their OpenAI-compatible API base URL, the key
environment variable name and documentation link, plus per-model facts
such as reasoning support, the thinking-intensity options the provider
accepts, the model family and release date (used to fold legacy
generations and order model lists newest-first), modality data (used to
tell text chat models from audio/image/embedding models) and the
community-maintained deprecation status. Provider and model metadata
comes from models.dev. Guided setup resolves a user-supplied provider id
(exact or case-insensitive) or endpoint base URL back to a catalog
provider through :meth:`ProviderCatalog.match_endpoint`, so custom slugs
and out-of-order capitalisation still receive full metadata. The one
exception is the base URL of first-party providers whose record omits
``api``: ``provider_endpoints.yaml`` supplies
that base URL and protocol, and a catalog ``api`` value always wins. The
JSON document is downloaded from models.dev (MIT-licensed, refreshed daily
by its maintainers), cached under the user configuration directory and
reused offline. ``SNOW_AGENT_CATALOG_URL`` overrides the endpoint. The
document is a flat map keyed by provider id; each value is that provider's
record.

Fault tolerance: models.dev is a community directory without field-level
schema guarantees. Missing fields, unexpected types or structural changes
never crash the process or silently emit bogus metadata:

- Unparseable provider entries (non-mapping records, invalid provider ids
  or malformed API URLs) are skipped and logged as
  ``provider_catalog_provider_skipped``.
- A record with no ``api`` (missing or null) and no bundled endpoint is
  skipped with the same event and reason ``missing_endpoint``.
- A damaged bundled endpoint entry (illegal URL, unknown protocol, unknown
  wire API or a non-mapping record) or a bundled file that is not valid YAML
  is discarded and logged; that provider is then skipped as missing an
  endpoint. Other entries and the process are unaffected.
- Unparseable model entries or corrupted model reasoning metadata degrade to
  a metadata-free :class:`CatalogModel` (still selectable, with
  ``reasoning=False`` and ``reasoning_options=()``) and are logged as
  ``provider_catalog_model_degraded``.

Caching: a cache younger than :data:`CATALOG_TTL_SECONDS` is served
without any network access. An older cache triggers one conditional
refresh: the stored ``etag`` travels as ``If-None-Match`` and models.dev
answers ``304 Not Modified`` (document unchanged; only the cache age is
renewed) or ``200`` with a fresh document and etag. When the refresh
attempt fails, the failure is recorded in the cache
(``refresh_failed_at``) and the stale cache is served immediately, with
no further network attempts for :data:`CATALOG_RETRY_SECONDS`; a
temporary network problem therefore never blocks provider setup nor
slows every subsequent load. Only when no valid cache exists at all
does loading raise ``provider_catalog_unavailable``.
:func:`read_cached_catalog` reads the cache purely offline: it never
touches the network and never writes.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import yaml

from .agent_models import _CONTROL_RE, _PROVIDER_ID_RE, _base_url_problem
from .config import ConfigStore
from .errors import SnowError
from .logutil import log_event

CATALOG_URL_ENV = "SNOW_AGENT_CATALOG_URL"
DEFAULT_CATALOG_URL = "https://models.dev/api.json"
CATALOG_FILENAME = "provider-catalog.json"

#: Seconds a cached catalog is served without a refresh attempt.
CATALOG_TTL_SECONDS = 7 * 24 * 3600

#: Seconds to wait after a failed refresh before trying the network again.
CATALOG_RETRY_SECONDS = 3600

#: Request APIs an ``openai``-protocol bundled endpoint may serve.
_ENDPOINT_WIRE_APIS = frozenset({"chat_completions", "responses"})
_ENDPOINT_PROTOCOLS = frozenset({"openai", "anthropic"})


class BundledEndpoint(NamedTuple):
    """One bundled first-party endpoint."""

    base_url: str
    protocol: str
    #: Request API an ``openai``-protocol endpoint serves: ``responses``
    #: (OpenAI Responses API) or the default ``chat_completions``.
    wire_api: str = "chat_completions"


class CatalogDownload(NamedTuple):
    """One catalog transport outcome.

    ``document is None`` means ``304 Not Modified``: the server reports
    the known ``etag`` still current, so the caller keeps its cached
    document. Otherwise ``document`` is the validated catalog and
    ``etag`` the entity tag to send with the next conditional request.
    """

    document: Mapping[str, Any] | None
    etag: str | None


class _CacheEntry(NamedTuple):
    """One on-disk cache record as ``(fetched_at, catalog, etag, refresh_failed_at)``."""

    fetched_at: float
    document: Mapping[str, Any]
    etag: str | None
    refresh_failed_at: float | None


_PROVIDER_ENDPOINTS_PATH = Path(__file__).with_name("provider_endpoints.yaml")
_CACHED_PROVIDER_ENDPOINTS: dict[str, BundledEndpoint] | None = None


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
    #: Whether the catalog states tool-calling support; ``None`` when the
    #: catalog does not say (never grounds for filtering).
    tool_call: bool | None
    context_length: int | None
    deprecated: bool
    #: Product line the model belongs to (e.g. ``glm``, ``glm-flash``);
    #: ``None`` when the catalog does not state one.
    family: str | None = None
    #: ISO release date used to order models newest-first; ``None`` when
    #: absent or not a valid date.
    release_date: str | None = None
    #: Whether the model is a text chat model (text input, text-only
    #: output) per the catalog's modality data; ``None`` when the catalog
    #: does not state modalities.
    text_chat: bool | None = None
    #: Native field declared by models.dev for interleaved reasoning.
    interleaved_field: str | None = None


@dataclass(frozen=True)
class CatalogMatch:
    """One catalog provider resolved for a setup request, plus how."""

    provider: CatalogProvider
    #: ``"id"`` when matched by provider id (exact or case-insensitive),
    #: ``"base_url"`` when matched by the endpoint's API base URL.
    matched_by: str


class ProviderCatalog:
    """Fault-tolerant read-access view over one fetched api.json document.

    Besides direct lookups by id, :meth:`match_endpoint` resolves the
    catalog provider behind a guided-setup request from the id and/or the
    base URL the user supplied.
    """

    def __init__(self, raw: Mapping[str, Any]) -> None:
        if not isinstance(raw, Mapping):
            log_event("provider_catalog_invalid", reason=type(raw).__name__)
            self._raw: Mapping[str, Any] = {}
        else:
            self._raw = raw

    def providers(self) -> list[CatalogProvider]:
        """Every valid provider exposing an API base, sorted by display name."""
        out: list[CatalogProvider] = []
        for provider_id, info in self._raw.items():
            parsed = _parse_catalog_provider(provider_id, info)
            if parsed is not None:
                out.append(parsed)
        out.sort(key=lambda item: (item.name.lower(), item.id))
        return out

    def provider(self, provider_id: str) -> CatalogProvider | None:
        """The catalog provider ``provider_id``, when valid and exposing an API base."""
        if not isinstance(provider_id, str) or provider_id not in self._raw:
            return None
        return _parse_catalog_provider(provider_id, self._raw.get(provider_id))

    def match_endpoint(
        self, provider_id: str | None, base_url: str | None = None
    ) -> CatalogMatch | None:
        """Resolve the catalog provider behind a guided-setup request.

        Matching order: the provider id exactly as given, then
        case-insensitively against the raw document keys (both reported as
        ``matched_by="id"``), then the supplied base URL compared against
        every valid provider's ``api_base`` with trailing slashes ignored
        (``matched_by="base_url"``; the smallest id wins a shared base
        URL, so the choice is deterministic). ``None`` when nothing
        matches; a ``None`` id or base URL skips the corresponding step.
        """
        if isinstance(provider_id, str):
            exact = self.provider(provider_id)
            if exact is not None:
                return CatalogMatch(provider=exact, matched_by="id")
            lowered = self.provider(provider_id.lower())
            if lowered is not None:
                return CatalogMatch(provider=lowered, matched_by="id")
        if isinstance(base_url, str) and base_url:
            target = base_url.rstrip("/")
            best: CatalogProvider | None = None
            for candidate in self.providers():
                if candidate.api_base.rstrip("/") == target and (
                    best is None or candidate.id < best.id
                ):
                    best = candidate
            if best is not None:
                return CatalogMatch(provider=best, matched_by="base_url")
        return None

    def models_for(self, provider_id: str) -> list[CatalogModel]:
        """The catalog models of ``provider_id``, sorted by model id.

        Unparseable model records with a valid id degrade to metadata-free
        entries (``reasoning=False``, ``reasoning_options=()``) so they remain
        selectable without crashing the wizard or ``/model`` picker.
        """
        info = self._raw.get(provider_id) if isinstance(provider_id, str) else None
        if not isinstance(info, Mapping):
            return []
        raw_models = info.get("models")
        if raw_models is None:
            return []
        items: list[tuple[Any, Any]] = []
        if isinstance(raw_models, Mapping):
            items = list(raw_models.items())
        elif isinstance(raw_models, list):
            log_event(
                "provider_catalog_models_degraded",
                provider=provider_id,
                reason="list_structure",
            )
            for entry in raw_models:
                if isinstance(entry, Mapping) and "id" in entry:
                    items.append((entry.get("id"), entry))
                elif isinstance(entry, str):
                    items.append((entry, None))
                else:
                    log_event(
                        "provider_catalog_model_skipped",
                        provider=provider_id,
                        reason=type(entry).__name__,
                    )
        else:
            log_event(
                "provider_catalog_models_invalid",
                provider=provider_id,
                reason=type(raw_models).__name__,
            )
            return []

        out: list[CatalogModel] = []
        seen_ids: set[str] = set()
        for raw_id, model in items:
            if (
                not isinstance(raw_id, str)
                or not raw_id.strip()
                or _CONTROL_RE.search(raw_id)
            ):
                log_event(
                    "provider_catalog_model_skipped",
                    provider=provider_id,
                    model=str(raw_id),
                    reason="invalid_model_id",
                )
                continue
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)
            out.append(_parse_catalog_model(provider_id, raw_id, model))
        out.sort(key=lambda item: item.id)
        return out

    def custom_reasoning_options(
        self, model_id: str, protocol: str
    ) -> tuple[Mapping[str, Any], ...] | None:
        """Look up thinking options without treating a relay as another provider.

        Prefer an explicit upstream namespace, then the protocol's own
        provider. Otherwise require agreement among same-id option lists.
        None means unknown, an empty tuple means a known plain model.
        """
        def lookup(provider_id: str, key: str) -> CatalogModel | None:
            info = self._raw.get(provider_id)
            models = info.get("models") if isinstance(info, Mapping) else None
            if not isinstance(models, Mapping) or key not in models:
                return None
            if self.provider(provider_id) is None:
                return None
            return _parse_catalog_model(provider_id, key, models[key])

        namespace, separator, upstream = model_id.partition("/")
        preferred = lookup(namespace, upstream) if separator else None
        preferred = preferred or lookup(protocol, model_id)
        if preferred is not None:
            return preferred.reasoning_options or (None if preferred.reasoning else ())

        options = None
        plain = False
        for provider_id in self._raw:
            record = lookup(provider_id, model_id)
            if record is None:
                continue
            if not record.reasoning_options:
                plain |= not record.reasoning
                continue
            if options is not None and options != record.reasoning_options:
                return None
            options = record.reasoning_options
        return options or (() if plain else None)


def load_provider_endpoints(path: Path | None = None) -> dict[str, tuple[str, str]]:
    """Load bundled first-party endpoints as ``{id: (base_url, protocol)}``.

    The default file is cached for the process. ``path`` bypasses that cache
    so tests can inject a damaged file. A damaged file or entry is discarded
    and logged; the remaining entries are still returned.
    """
    return {
        provider_id: (endpoint.base_url, endpoint.protocol)
        for provider_id, endpoint in _bundled_endpoints(path).items()
    }


def responses_base_urls(path: Path | None = None) -> frozenset[str]:
    """Base URLs of bundled endpoints served through the Responses API.

    Shares the cache and damaged-entry handling of
    :func:`load_provider_endpoints`; an entry without ``wire_api`` is not
    included.
    """
    return frozenset(
        endpoint.base_url
        for endpoint in _bundled_endpoints(path).values()
        if endpoint.wire_api == "responses"
    )


def _bundled_endpoints(path: Path | None) -> dict[str, BundledEndpoint]:
    """The bundled table as ``(base_url, protocol, wire_api)`` records."""
    global _CACHED_PROVIDER_ENDPOINTS
    if path is None and _CACHED_PROVIDER_ENDPOINTS is not None:
        return _CACHED_PROVIDER_ENDPOINTS
    table = _read_provider_endpoints(path if path is not None else _PROVIDER_ENDPOINTS_PATH)
    if path is None:
        _CACHED_PROVIDER_ENDPOINTS = table
    return table


def _read_provider_endpoints(path: Path) -> dict[str, BundledEndpoint]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        log_event("provider_endpoints_invalid", reason="unreadable")
        return {}
    except yaml.YAMLError:
        log_event("provider_endpoints_invalid", reason="yaml_error")
        return {}
    if not isinstance(loaded, Mapping):
        log_event("provider_endpoints_invalid", reason=type(loaded).__name__)
        return {}
    table: dict[str, BundledEndpoint] = {}
    for provider_id, entry in loaded.items():
        if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
            log_event(
                "provider_endpoints_entry_skipped",
                provider=str(provider_id),
                reason="invalid_provider_id",
            )
            continue
        parsed = _parse_endpoint_entry(provider_id, entry)
        if parsed is not None:
            table[provider_id] = parsed
    return table


def _parse_endpoint_entry(provider_id: str, entry: Any) -> BundledEndpoint | None:
    if not isinstance(entry, Mapping):
        log_event(
            "provider_endpoints_entry_skipped",
            provider=provider_id,
            reason="invalid_record_type",
        )
        return None
    protocol = entry.get("protocol")
    if protocol not in _ENDPOINT_PROTOCOLS:
        log_event(
            "provider_endpoints_entry_skipped",
            provider=provider_id,
            reason="invalid_protocol",
        )
        return None
    wire_api = entry.get("wire_api", "chat_completions")
    if wire_api not in _ENDPOINT_WIRE_APIS:
        log_event(
            "provider_endpoints_entry_skipped",
            provider=provider_id,
            reason="invalid_wire_api",
        )
        return None
    base_url = entry.get("base_url")
    if (
        not isinstance(base_url, str)
        or not base_url.strip()
        or _CONTROL_RE.search(base_url)
        or _base_url_problem(base_url) is not None
    ):
        log_event(
            "provider_endpoints_entry_skipped",
            provider=provider_id,
            reason="invalid_base_url",
        )
        return None
    return BundledEndpoint(base_url=base_url, protocol=protocol, wire_api=wire_api)


def _resolve_catalog_endpoint(provider_id: str, info: Mapping[str, Any]) -> tuple[str, str] | None:
    """Catalog ``api`` wins; otherwise the bundled first-party endpoint."""
    raw_api = info.get("api")
    if raw_api is not None:
        if (
            not isinstance(raw_api, str)
            or not raw_api.strip()
            or _CONTROL_RE.search(raw_api)
            or _base_url_problem(raw_api) is not None
        ):
            log_event(
                "provider_catalog_provider_skipped",
                provider=provider_id,
                reason="invalid_api_url",
            )
            return None
        path = urlsplit(raw_api).path or ""
        protocol = "anthropic" if "/anthropic" in path else "openai"
        return raw_api, protocol
    bundled = load_provider_endpoints().get(provider_id)
    if bundled is None:
        log_event(
            "provider_catalog_provider_skipped",
            provider=provider_id,
            reason="missing_endpoint",
        )
        return None
    return bundled


def _parse_catalog_provider(provider_id: Any, info: Any) -> CatalogProvider | None:
    """Parse one provider record; returns ``None`` (logging anomalies) when unusable."""
    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        log_event(
            "provider_catalog_provider_skipped",
            provider=str(provider_id),
            reason="invalid_provider_id",
        )
        return None
    if not isinstance(info, Mapping):
        log_event(
            "provider_catalog_provider_skipped",
            provider=provider_id,
            reason="invalid_record_type",
        )
        return None
    endpoint = _resolve_catalog_endpoint(provider_id, info)
    if endpoint is None:
        return None
    api_base, protocol = endpoint

    raw_name = info.get("name")
    if raw_name is None:
        name = provider_id
    elif isinstance(raw_name, str) and raw_name.strip() and not _CONTROL_RE.search(raw_name):
        name = raw_name
    else:
        log_event(
            "provider_catalog_provider_degraded",
            provider=provider_id,
            field="name",
            reason=type(raw_name).__name__,
        )
        name = provider_id

    env_var = _first_env_var(info.get("env"), provider_id=provider_id)

    raw_doc = info.get("doc")
    if raw_doc is None:
        doc_url = None
    elif isinstance(raw_doc, str) and raw_doc.strip() and not _CONTROL_RE.search(raw_doc):
        doc_url = raw_doc
    else:
        log_event(
            "provider_catalog_provider_degraded",
            provider=provider_id,
            field="doc",
            reason=type(raw_doc).__name__,
        )
        doc_url = None

    return CatalogProvider(
        id=provider_id,
        name=name,
        api_base=api_base,
        protocol=protocol,
        env_var=env_var,
        doc_url=doc_url,
    )


def _first_env_var(env: Any, *, provider_id: str) -> str | None:
    """The key environment variable name; malformed values degrade to ``None``."""
    if env is None:
        return None
    if isinstance(env, str):
        if env.strip() and not _CONTROL_RE.search(env):
            return env
        log_event(
            "provider_catalog_provider_degraded",
            provider=provider_id,
            field="env",
            reason="invalid_env_string",
        )
        return None
    if isinstance(env, list):
        for item in env:
            if isinstance(item, str) and item.strip() and not _CONTROL_RE.search(item):
                return item
        if env:
            log_event(
                "provider_catalog_provider_degraded",
                provider=provider_id,
                field="env",
                reason="invalid_env_list",
            )
        return None
    log_event(
        "provider_catalog_provider_degraded",
        provider=provider_id,
        field="env",
        reason=type(env).__name__,
    )
    return None


def _degraded_catalog_model(model_id: str) -> CatalogModel:
    return CatalogModel(
        id=model_id,
        name=None,
        reasoning=False,
        reasoning_options=(),
        tool_call=None,
        context_length=None,
        deprecated=False,
    )


def _parse_catalog_model(provider_id: str, model_id: str, model: Any) -> CatalogModel:
    if not isinstance(model, Mapping):
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            reason="invalid_record_type",
        )
        return _degraded_catalog_model(model_id)

    raw_name = model.get("name")
    if raw_name is None:
        name = None
    elif isinstance(raw_name, str) and raw_name.strip() and not _CONTROL_RE.search(raw_name):
        name = raw_name
    else:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="name",
            reason=type(raw_name).__name__,
        )
        name = None

    raw_reasoning = model.get("reasoning")
    reasoning_bad = False
    if raw_reasoning is None:
        reasoning = False
    elif isinstance(raw_reasoning, bool):
        reasoning = raw_reasoning
    else:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="reasoning",
            reason=type(raw_reasoning).__name__,
        )
        reasoning = False
        reasoning_bad = True

    options, options_bad = sanitize_reasoning_options(
        model.get("reasoning_options"), provider_id=provider_id, model_id=model_id
    )
    if reasoning_bad or (options_bad and not options):
        reasoning = False
        options = ()

    raw_tool_call = model.get("tool_call")
    if raw_tool_call is None:
        tool_call = None
    elif isinstance(raw_tool_call, bool):
        tool_call = raw_tool_call
    else:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="tool_call",
            reason=type(raw_tool_call).__name__,
        )
        tool_call = None

    raw_limit = model.get("limit")
    context_length: int | None = None
    if raw_limit is not None:
        if isinstance(raw_limit, Mapping):
            raw_ctx = raw_limit.get("context")
            if raw_ctx is not None:
                if (
                    isinstance(raw_ctx, int)
                    and not isinstance(raw_ctx, bool)
                    and raw_ctx > 0
                ):
                    context_length = raw_ctx
                else:
                    log_event(
                        "provider_catalog_model_degraded",
                        provider=provider_id,
                        model=model_id,
                        field="limit.context",
                        reason=type(raw_ctx).__name__,
                    )
        else:
            log_event(
                "provider_catalog_model_degraded",
                provider=provider_id,
                model=model_id,
                field="limit",
                reason=type(raw_limit).__name__,
            )

    raw_status = model.get("status")
    if raw_status is None:
        deprecated = False
    elif isinstance(raw_status, str):
        deprecated = raw_status == "deprecated"
    else:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="status",
            reason=type(raw_status).__name__,
        )
        deprecated = False

    raw_family = model.get("family")
    if raw_family is None:
        family = None
    elif isinstance(raw_family, str) and raw_family.strip() and not _CONTROL_RE.search(raw_family):
        family = raw_family.strip()
    else:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="family",
            reason=type(raw_family).__name__,
        )
        family = None

    raw_release = model.get("release_date")
    release_date: str | None = None
    if isinstance(raw_release, str):
        try:
            release_date = date.fromisoformat(raw_release.strip()).isoformat()
        except ValueError:
            log_event(
                "provider_catalog_model_degraded",
                provider=provider_id,
                model=model_id,
                field="release_date",
                reason="invalid_date",
            )
    elif raw_release is not None:
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="release_date",
            reason=type(raw_release).__name__,
        )

    text_chat = _parse_text_chat(
        model.get("modalities"), provider_id=provider_id, model_id=model_id
    )

    if model.get("type") in ("decision", "embedding"):
        text_chat = False

    interleaved = model.get("interleaved")
    field = interleaved.get("field") if isinstance(interleaved, Mapping) else None
    return CatalogModel(
        id=model_id,
        name=name,
        interleaved_field=field if isinstance(field, str) else None,
        reasoning=reasoning,
        reasoning_options=options,
        tool_call=tool_call,
        context_length=context_length,
        deprecated=deprecated,
        family=family,
        release_date=release_date,
        text_chat=text_chat,
    )


def _parse_text_chat(
    raw_modalities: Any, *, provider_id: str, model_id: str
) -> bool | None:
    """Whether the catalog marks the model a text chat model.

    ``True`` requires text among the input modalities and a text-only
    output; anything else with stated modalities is ``False`` (audio,
    image or embedding outputs). Missing or malformed data degrades to
    ``None`` (unknown, never filtered).
    """
    if raw_modalities is None:
        return None
    if not isinstance(raw_modalities, Mapping):
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="modalities",
            reason=type(raw_modalities).__name__,
        )
        return None
    raw_in = raw_modalities.get("input")
    raw_out = raw_modalities.get("output")
    if not isinstance(raw_in, list) or not isinstance(raw_out, list):
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="modalities.input_output",
            reason="missing_side",
        )
        return None
    if not all(isinstance(item, str) for item in raw_in + raw_out):
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="modalities.input_output",
            reason="invalid_entry",
        )
        return None
    return "text" in raw_in and raw_out == ["text"]


def sanitize_reasoning_options(
    raw_options: Any,
    *,
    provider_id: str,
    model_id: str,
) -> tuple[tuple[Mapping[str, Any], ...], bool]:
    """Validate and normalize a model's ``reasoning_options`` list."""
    if raw_options is None:
        return (), False
    if not isinstance(raw_options, list):
        log_event(
            "provider_catalog_model_degraded",
            provider=provider_id,
            model=model_id,
            field="reasoning_options",
            reason=type(raw_options).__name__,
        )
        return (), True

    valid: list[Mapping[str, Any]] = []
    had_invalid = False
    for option in raw_options:
        if not isinstance(option, Mapping):
            had_invalid = True
            log_event(
                "provider_catalog_model_degraded",
                provider=provider_id,
                model=model_id,
                field="reasoning_options",
                reason=type(option).__name__,
            )
            continue
        kind = option.get("type")
        if kind == "toggle":
            valid.append({"type": "toggle"})
        elif kind == "effort":
            raw_values = option.get("values")
            if not isinstance(raw_values, list):
                had_invalid = True
                log_event(
                    "provider_catalog_model_degraded",
                    provider=provider_id,
                    model=model_id,
                    field="reasoning_options.values",
                    reason=type(raw_values).__name__,
                )
                continue
            clean_values: list[str] = []
            for value in raw_values:
                if (
                    isinstance(value, str)
                    and value.strip()
                    and not _CONTROL_RE.search(value)
                ):
                    clean_values.append(value)
                else:
                    had_invalid = True
                    log_event(
                        "provider_catalog_model_degraded",
                        provider=provider_id,
                        model=model_id,
                        field="reasoning_options.values",
                        reason=type(value).__name__,
                    )
            if clean_values:
                valid.append({"type": "effort", "values": clean_values})
            else:
                had_invalid = True
        elif kind == "budget_tokens":
            raw_min = option.get("min")
            if raw_min is None:
                valid.append({"type": "budget_tokens"})
            elif (
                isinstance(raw_min, int)
                and not isinstance(raw_min, bool)
                and 0 < raw_min <= 16384
            ):
                valid.append({"type": "budget_tokens", "min": raw_min})
            else:
                had_invalid = True
                log_event(
                    "provider_catalog_model_degraded",
                    provider=provider_id,
                    model=model_id,
                    field="reasoning_options.min",
                    reason=type(raw_min).__name__,
                )
        else:
            had_invalid = True
            log_event(
                "provider_catalog_model_degraded",
                provider=provider_id,
                model=model_id,
                field="reasoning_options.type",
                reason=str(kind),
            )
    return tuple(valid), had_invalid


def catalog_cache_path() -> Path:
    """The cache file location inside the user configuration directory."""
    return ConfigStore().base_dir / CATALOG_FILENAME


def load_catalog(
    *,
    force: bool = False,
    fetch: Callable[[str, str | None], CatalogDownload] | None = None,
) -> ProviderCatalog:
    """Load the provider catalog, refreshing the cache only when it can help.

    Policy: a cache younger than :data:`CATALOG_TTL_SECONDS` is served
    as-is; a cache whose last refresh attempt failed less than
    :data:`CATALOG_RETRY_SECONDS` ago is served stale without touching
    the network. Otherwise one conditional download attempt runs through
    ``fetch`` (which overrides the HTTP transport; tests inject fakes),
    sending the stored ``etag`` as ``If-None-Match``. ``force=True``
    skips both waits but still conditions on the etag. A ``200``
    rewrites the cache with the new document and etag; ``304 Not
    Modified`` keeps the cached document and etag and only renews the
    cache age. On failure the stale cache is served and the failure is
    recorded; with no cache at all the failure surfaces as
    ``provider_catalog_unavailable``.
    """
    cache_path = catalog_cache_path()
    cached = _read_cache(cache_path)
    now = time.time()
    if cached is not None and not force:
        if now - cached.fetched_at < CATALOG_TTL_SECONDS:
            return ProviderCatalog(cached.document)
        if (
            cached.refresh_failed_at is not None
            and now - cached.refresh_failed_at < CATALOG_RETRY_SECONDS
        ):
            return ProviderCatalog(cached.document)
    url = os.environ.get(CATALOG_URL_ENV) or DEFAULT_CATALOG_URL
    try:
        download = (fetch or _http_fetch)(url, cached.etag if cached is not None else None)
        document = download.document
        if document is None and cached is None:
            raise ValueError("304 Not Modified without a cached document")
        if document is not None:
            _validate_document(document)
    except Exception as err:  # noqa: BLE001 - any transport failure falls back
        if cached is not None:
            _mark_refresh_failed(cache_path, cached)
            log_event("provider_catalog_stale_served", reason=type(err).__name__)
            return ProviderCatalog(cached.document)
        raise _unavailable(url, err) from err
    if document is None:
        document = cached.document
        etag = download.etag or cached.etag
    else:
        etag = download.etag
    _write_cache(
        cache_path,
        document=document,
        fetched_at=time.time(),
        etag=etag,
        refresh_failed_at=None,
    )
    catalog = ProviderCatalog(document)
    log_event("provider_catalog_refreshed", providers=len(catalog.providers()))
    return catalog


def read_cached_catalog() -> ProviderCatalog | None:
    """The valid cached catalog, read purely offline.

    Never touches the network and never writes; ``None`` when no valid
    cache file exists.
    """
    cached = _read_cache(catalog_cache_path())
    return ProviderCatalog(cached.document) if cached is not None else None


def _validate_document(payload: Any) -> None:
    """Reject documents without at least one valid API-backed provider record."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("catalog document is not a non-empty provider mapping")
    if not any(
        _parse_catalog_provider(provider_id, info) is not None
        for provider_id, info in payload.items()
    ):
        raise ValueError("catalog document lists no API-backed providers")


def _http_fetch(url: str, etag: str | None = None) -> CatalogDownload:
    """Download the catalog document (conditionally when ``etag`` is known).

    A ``304 Not Modified`` answer yields ``CatalogDownload(None, etag)``;
    otherwise the response body is parsed, validated and returned together
    with the response ``etag``. httpx2 loads lazily.
    """
    import httpx2

    headers = {"If-None-Match": etag} if etag else None
    with httpx2.Client(
        timeout=httpx2.Timeout(30.0, connect=10.0), follow_redirects=True
    ) as client:
        response = client.get(url, headers=headers)
        if response.status_code == 304:
            return CatalogDownload(None, etag)
        response.raise_for_status()
        payload = response.json()
    _validate_document(payload)
    return CatalogDownload(payload, response.headers.get("etag") or None)


def cached_endpoint_model(provider_id: str, base_url: str, model: str) -> CatalogModel | None:
    """Resolve wire capabilities offline, even when a local alias shadows a catalog id."""
    cached = _read_cache(catalog_cache_path())
    if cached is None:
        return None
    catalog = ProviderCatalog(cached.document)
    match = catalog.match_endpoint(provider_id)
    if match is None or match.provider.api_base.rstrip("/") != base_url.rstrip("/"):
        match = catalog.match_endpoint(None, base_url)
    if match is None:
        return None
    return next((m for m in catalog.models_for(match.provider.id) if m.id == model), None)


def _read_cache(cache_path: Path) -> _CacheEntry | None:
    """The cached record; ``None`` when absent or broken.

    The optional ``etag`` and ``refresh_failed_at`` keys of older cache
    files default to ``None``; wrong-typed values degrade the same way.
    """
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
    try:
        _validate_document(document)
    except ValueError:
        return None
    raw_etag = payload.get("etag")
    raw_failed = payload.get("refresh_failed_at")
    return _CacheEntry(
        fetched_at=float(fetched_at),
        document=document,
        etag=raw_etag if isinstance(raw_etag, str) and raw_etag else None,
        refresh_failed_at=(
            float(raw_failed) if isinstance(raw_failed, (int, float)) else None
        ),
    )


def _write_cache(
    cache_path: Path,
    *,
    document: Mapping[str, Any],
    fetched_at: float,
    etag: str | None,
    refresh_failed_at: float | None,
) -> None:
    """Atomically (re)write the cache file with owner-only permissions."""
    store = ConfigStore(base_dir=cache_path.parent)
    store.ensure_layout()
    payload = (
        json.dumps(
            {
                "fetched_at": fetched_at,
                "catalog": document,
                "etag": etag,
                "refresh_failed_at": refresh_failed_at,
            }
        )
        + "\n"
    )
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


def _mark_refresh_failed(cache_path: Path, cached: _CacheEntry) -> None:
    """Best-effort: record the failed refresh, keeping the rest of the cache.

    Only ``refresh_failed_at`` changes; document, ``fetched_at`` and etag
    stay as they are. Write errors are ignored: serving the stale cache
    must never turn a failed refresh into a crash.
    """
    try:
        _write_cache(
            cache_path,
            document=cached.document,
            fetched_at=cached.fetched_at,
            etag=cached.etag,
            refresh_failed_at=time.time(),
        )
    except Exception:  # noqa: BLE001 - runs inside load_catalog's fallback
        pass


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
