"""Live model discovery for one configured provider endpoint.

The guided setup asks the provider itself which models it serves: OpenAI
protocol endpoints answer ``GET <base_url>/models`` through the ``openai``
SDK (``client.models.list()``), Anthropic protocol endpoints answer
``GET <base_url>/v1/models`` through the ``anthropic`` SDK
(``client.models.list()``). Both clients run on the shared ``httpx2`` stack.
The catalog (:mod:`snow_agent.core.provider_catalog`) never replaces that
answer; it fills in per-model metadata (display name, reasoning support and
the thinking-intensity options) and acts as the list of last resort when the
endpoint implements no listing route. Only ids and metadata flow through
this module - never the API key beyond the provider request itself.

Providers keep serving models long after they stopped being worth offering,
so the merged list is curated down to the models a chat agent would
reasonably pick, newest first:

- Models with an endpoint-published ``shutdown_date`` are dropped: the
  published date is the provider's deprecation notice, arrived or not
  (OpenAI-family endpoints publish one; others omit it).
- Dated snapshots (``base-YYYY-MM-DD``) whose ``base`` alias is also served
  are dropped - the alias represents the generation.
- Ids with a full segment naming a non-chat product line (tts, whisper,
  embedding, image, audio, moderation, ...) are dropped whatever the
  catalog says about them.
- Models the catalog marks ``deprecated``, or catalog-known models that are
  not text chat models (no tool calling), are dropped. A dated snapshot
  with no catalog record of its own inherits its ``base`` alias's catalog
  record, so the same rules reach it.
- One first-party exception: MiniMax retired ``MiniMax-M2.7`` but still
  serves that id to subscribers of its former plan (requests are routed to
  ``MiniMax-M3.1-Flash`` and billed under the M2.7 plan), so on MiniMax's
  first-party catalog providers the exact id stays despite the ``deprecated``
  mark and does not fold into the newer ``minimax-m`` releases. No other
  deprecated model and no qualifier variant is kept. The retained id runs on
  the routed model's thinking-intensity options; its other metadata is its
  own record's.
- A lettered qualifier variant (``-pro``, ``-highspeed``, ``-healthcare``,
  trailing ``@region`` markers ignored) with no catalog record of its own
  inherits only its base's lifecycle: deprecated flag, family and release
  date - never the base's name or reasoning metadata. Digit-only suffixes
  (``5``, ``0813``, ISO dates) are newer generations or snapshots, not
  variants.
- Within one catalog model family only the newest served release is kept:
  legacy generations of the same line fold into their successor. A
  qualifier variant folds and sorts by its base's release date when both
  share one family, so a same-generation variant can neither displace its
  base nor outrank it, while older generations fold together with their
  variants.
- Models the catalog knows nothing about stay on a custom endpoint, and on
  a catalog provider only while the catalog-known models are fewer than
  twice their number: a catalog that evidently describes the provider
  leaves an id out on purpose (specialty endpoint or alias).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from .errors import SnowError
from .logutil import log_event
from .model_adapter import _anthropic_base_url
from .provider_catalog import CatalogModel, ProviderCatalog, sanitize_reasoning_options

#: HTTP timeouts (seconds) for the listing requests.
_LISTING_TIMEOUT = 30.0
_LISTING_CONNECT_TIMEOUT = 10.0


@dataclass(frozen=True)
class EndpointModel:
    """One model object returned by the provider's listing route."""

    id: str
    #: ISO shutdown date the provider publishes for the model, if any.
    retire_date: str | None
    kind: str | None = None
    apis: tuple[str, ...] | None = None
    reasoning_options: tuple[Mapping[str, Any], ...] | None = None
    context_window: int | None = None


@dataclass(frozen=True)
class DiscoveredModel:
    """One model a provider serves, with catalog metadata where known."""

    id: str
    name: str | None
    reasoning: bool
    reasoning_options: tuple[Mapping[str, Any], ...]
    source: str
    #: Catalog release date (ISO) used for newest-first ordering.
    release_date: str | None = None
    #: Endpoint context window in tokens, falling back to the catalog.
    context_window: int | None = None

    def to_config(self) -> dict[str, Any]:
        """Model entry shared by the setup command and the interactive wizard."""
        entry: dict[str, Any] = {"id": self.id}
        if self.name:
            entry["name"] = self.name
        entry["reasoning"] = self.reasoning
        if self.reasoning_options:
            entry["reasoning_options"] = [dict(option) for option in self.reasoning_options]
        if self.context_window is not None:
            entry["context_window"] = self.context_window
        return entry


def _openai_listing_client(base_url: str, api_key: str) -> Any:
    """Build the ``openai`` SDK client for ``GET /models``.

    Module-level seam so tests inject a client bound to a scripted
    transport. Retries stay off: one attempt, one mapped outcome.
    """
    import httpx2
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_LISTING_TIMEOUT, connect=_LISTING_CONNECT_TIMEOUT),
    )


def _anthropic_listing_client(base_url: str, api_key: str) -> Any:
    """Build the ``anthropic`` SDK client for ``GET /v1/models``.

    Module-level seam so tests inject a client bound to a scripted
    ``httpx2`` transport. Retries stay off: one attempt, one mapped outcome.
    """
    import httpx2
    from anthropic import AsyncAnthropic

    return AsyncAnthropic(
        base_url=_anthropic_base_url(base_url),
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_LISTING_TIMEOUT, connect=_LISTING_CONNECT_TIMEOUT),
    )


def _resolve_listing_headers(
    headers: Mapping[str, str] | None, api_key: str
) -> dict[str, str] | None:
    if not headers:
        return None
    return {
        key: value.replace("{api_key}", api_key).replace("$api_key", api_key)
        for key, value in headers.items()
    }


async def list_endpoint_models(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    headers: Mapping[str, str] | None = None,
) -> list[EndpointModel]:
    """Model records served by the provider's own listing endpoint.

    Each record carries the id plus the provider-published ``shutdown_date``
    (normalized to an ISO date) when the listing exposes one. Raises
    :class:`SnowError` (``model_auth_failed``, ``model_rate_limited``,
    ``model_list_unavailable`` or ``model_request_failed``) when the endpoint
    rejects the request; the messages carry the status category only, never
    the key or body.
    """
    extra_headers = _resolve_listing_headers(headers, api_key)
    list_kwargs: dict[str, Any] = {}
    if extra_headers:
        list_kwargs["extra_headers"] = extra_headers
    client = (
        _anthropic_listing_client(base_url, api_key)
        if protocol == "anthropic"
        else _openai_listing_client(base_url, api_key)
    )
    try:
        page = await client.models.list(**list_kwargs)
    except SnowError:
        raise
    except Exception as err:  # noqa: BLE001 - mapped to a SnowError below
        raise _listing_exception_error(protocol, err) from err
    finally:
        await _aclose_quietly(client)
    records = [
        EndpointModel(
            id=model.id,
            retire_date=_retire_date(model),
            kind=getattr(model, "type", None),
            apis=tuple(model.api) if isinstance(getattr(model, "api", None), Mapping) else None,
            reasoning_options=_listed_options(model, protocol),
            context_window=_listed_context_window(model),
        )
        for model in getattr(page, "data", None) or ()
        if isinstance(getattr(model, "id", None), str) and model.id
    ]
    log_event("provider_models_listed", protocol=protocol, count=len(records))
    return records


def _listed_context_window(model: Any) -> int | None:
    """A relay can publish its own window for each route."""
    for field in ("context_window", "context_length"):
        value = getattr(model, field, None)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _listed_options(model: Any, protocol: str) -> tuple[Mapping[str, Any], ...] | None:
    """Read explicit endpoint levels, distinguishing missing metadata from opt-out."""
    if getattr(model, "reasoning", None) is False:
        return ()
    raw = getattr(model, "reasoning_options", None)
    if raw is None or raw == []:
        levels = getattr(model, "supported_reasoning_efforts", None)
        effort = getattr(getattr(model, "capabilities", None), "effort", None)
        if levels == [] or (levels is None and getattr(effort, "supported", None) is False):
            return ()
        if levels is None and getattr(effort, "supported", False) is True:
            levels = [
                level for level in ("low", "medium", "high", "xhigh", "max")
                if getattr(getattr(effort, level, None), "supported", False) is True
            ]
        if not isinstance(levels, list):
            return None
        raw = [{"type": "effort", "values": levels}]
    options, invalid = sanitize_reasoning_options(raw, provider_id=protocol, model_id=model.id)
    return None if invalid and not options else options


def _retire_date(model: Any) -> str | None:
    """The model object's ``shutdown_date`` as an ISO date, when publishable."""
    raw = getattr(model, "shutdown_date", None)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10]).isoformat()
    except ValueError:
        return None


async def discover_models(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    catalog_models: Sequence[CatalogModel] = (),
    headers: Mapping[str, str] | None = None,
    catalog_provider_id: str | None = None,
    catalog: ProviderCatalog | None = None,
) -> list[DiscoveredModel]:
    """Discover the provider's models, preferring the live endpoint.

    The endpoint listing wins when it answers; catalog entries enrich
    those ids with reasoning metadata. Both sources are curated to the
    currently offerable models (see the module docstring) and ordered
    newest-first. The catalog list is served as a fallback only when the
    endpoint exposes no listing route or could not be reached
    (``model_list_unavailable`` / ``model_request_failed``), marked with
    source ``"catalog"``. Credential and rate-limit failures surface
    immediately - a wrong key must not silently succeed on the catalog
    list. Without any usable source the endpoint error surfaces.

    ``catalog_provider_id`` is the catalog provider ``catalog_models``
    belong to (the ``match_endpoint`` result, ``None`` for a custom
    endpoint); it decides which catalog-deprecated ids the provider still
    serves (:data:`_RETAINED_DEPRECATED`).

    For a custom endpoint, the full ``catalog`` supplies thinking options
    only. It cannot add models, affect filtering or replace the live list.
    """
    live: list[EndpointModel] | None = None
    failure: SnowError | None = None
    try:
        live = await list_endpoint_models(
            protocol=protocol, base_url=base_url, api_key=api_key, headers=headers
        )
    except SnowError as err:
        failure = err
    retained = _retained_ids(catalog_provider_id)
    catalog_by_id = {model.id: model for model in catalog_models}
    if live is not None:
        # A relay can reuse a catalog slug while serving additional models.
        # Keep provider-specific curation, but resolve thinking on the relay.
        custom = not catalog_provider_id and not catalog_models
        if catalog is not None and catalog_provider_id is not None:
            provider = catalog.provider(catalog_provider_id)
            if provider is not None:
                custom = provider.api_base.rstrip("/") != base_url.rstrip("/")
        return _curate_endpoint_models(
            live, catalog_by_id, protocol=protocol, retained=retained,
            custom_catalog=(catalog or ProviderCatalog({})) if custom else None,
        )
    fallback_allowed = failure is not None and failure.code in (
        "model_list_unavailable",
        "model_request_failed",
    )
    usable = _curate_catalog_models(catalog_models, catalog_by_id, retained=retained)
    if fallback_allowed and usable:
        log_event("provider_models_catalog_fallback", protocol=protocol, count=len(usable))
        return usable
    assert failure is not None
    raise failure


# ---- curation ---------------------------------------------------------------


#: A dated snapshot id such as ``gpt-4.1-2025-04-14``: a base alias plus an
#: ISO calendar date suffix.
_SNAPSHOT_RE = re.compile(r"^(?P<base>.+)-(?P<date>\d{4}-\d{2}-\d{2})$")

#: Any ASCII letter, marking a qualifier suffix segment (``-pro`` vs ``0813``).
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")

#: Full-segment product words that mark non-chat models, whatever the
#: catalog says (it lists a few transcription and audio models as chat).
_NON_CHAT_WORDS = frozenset(
    {
        "audio",
        "healthcare",
        "tts",
        "whisper",
        "transcribe",
        "diarize",
        "embedding",
        "embeddings",
        "embed",
        "rerank",
        "reranker",
        "realtime",
        "live",
        "moderation",
        "guard",
        "image",
        "video",
        "sora",
        "dall",
    }
)

#: MiniMax's first-party catalog providers and the exact model id the
#: curation keeps for each although the catalog marks it deprecated. MiniMax
#: retired ``MiniMax-M2.7`` but still serves the id to subscribers of its
#: former plan: the request is routed to ``MiniMax-M3.1-Flash`` and billed
#: under the M2.7 plan, so the id has to go out unchanged. Exact id match
#: only - no qualifier variant (``-highspeed``), no other generation and no
#: other provider's model is part of that arrangement. Name, release date
#: and context window stay the id's own catalog record: the endpoint still
#: limits input by the M2.7 context window, so the window is not the routed
#: model's. Only the thinking-intensity options follow the routed model
#: (:data:`_RETAINED_ROUTING`): the retired id's record carries none.
_RETAINED_DEPRECATED: Mapping[str, frozenset[str]] = {
    provider_id: frozenset({"MiniMax-M2.7"})
    for provider_id in (
        "minimax",
        "minimax-coding-plan",
        "minimax-cn",
        "minimax-cn-coding-plan",
    )
}

#: The served model each retained id is routed to, whose reasoning support
#: and thinking-intensity options the retained id runs on.
_RETAINED_ROUTING: Mapping[str, str] = {"MiniMax-M2.7": "MiniMax-M3.1-Flash"}


def _retained_ids(catalog_provider_id: str | None) -> frozenset[str]:
    """The deprecated model ids kept for ``catalog_provider_id``."""
    if not catalog_provider_id:
        return frozenset()
    return _RETAINED_DEPRECATED.get(catalog_provider_id, frozenset())


def _reasoning_metadata(
    model_id: str,
    catalog_model: CatalogModel | None,
    catalog_by_id: Mapping[str, CatalogModel],
    *,
    retained: frozenset[str] = frozenset(),
) -> tuple[bool, tuple[Mapping[str, Any], ...]]:
    """``(reasoning, reasoning_options)`` for ``model_id``.

    A retained id takes both from the model its provider routes it to when
    the catalog lists that model. Every other id, and a retained id whose
    routed model is not listed, runs on its own record.
    """
    if model_id in retained:
        routed_id = _RETAINED_ROUTING.get(model_id)
        routed = catalog_by_id.get(routed_id) if routed_id else None
        if routed is not None:
            return routed.reasoning, routed.reasoning_options
    if catalog_model is None:
        return False, ()
    return catalog_model.reasoning, catalog_model.reasoning_options


def _curate_endpoint_models(
    live: Sequence[EndpointModel],
    catalog_by_id: Mapping[str, CatalogModel],
    *,
    protocol: str,
    custom_catalog: ProviderCatalog | None = None,
    retained: frozenset[str] = frozenset(),
) -> list[DiscoveredModel]:
    """Curate the endpoint listing to the currently offerable models.

    Ids in ``retained`` survive the catalog's deprecation mark and the
    family fold.
    """
    seen: dict[str, EndpointModel] = {}
    for record in live:
        seen.setdefault(record.id, record)
    kept: list[tuple[EndpointModel, CatalogModel | None]] = []
    dropped_retired = dropped_catalog = dropped_snapshots = dropped_non_chat = 0
    for record in seen.values():
        if record.retire_date is not None:
            # The published shutdown date is the deprecation notice itself.
            dropped_retired += 1
            continue
        base = _snapshot_base(record.id)
        if base is not None and base in seen:
            # The undated alias is served too; it stands for the generation.
            dropped_snapshots += 1
            continue
        if record.kind in ("decision", "embedding") or _is_non_chat_id(record.id):
            dropped_non_chat += 1
            continue
        catalog_model = _resolve_catalog_model(record.id, catalog_by_id)
        if _catalog_blocked(catalog_model) and record.id not in retained:
            dropped_catalog += 1
            continue
        kept.append((record, catalog_model))
    kept, dropped_uncatalogued = _drop_uncatalogued(kept)
    kept = _fold_superseded(kept, catalog_by_id, retained=retained)
    effective_dates = {
        record.id: _effective_release_date(record.id, catalog_model, catalog_by_id)
        for record, catalog_model in kept
    }
    out = []
    for record, catalog_model in kept:
        if custom_catalog is not None and record.id not in retained:
            options = record.reasoning_options
            if options is None:
                if catalog_model is None:
                    options = custom_catalog.custom_reasoning_options(record.id, protocol)
                elif catalog_model.reasoning_options or not catalog_model.reasoning:
                    options = catalog_model.reasoning_options
            reasoning = bool(options)
            reasoning_options = options if options is not None else ({"type": "manual_effort"},)
        else:
            reasoning, reasoning_options = _reasoning_metadata(
                record.id, catalog_model, catalog_by_id, retained=retained
            )
        out.append(
            DiscoveredModel(
                id=record.id,
                name=catalog_model.name if catalog_model else None,
                reasoning=reasoning,
                reasoning_options=reasoning_options,
                source="endpoint",
                release_date=catalog_model.release_date if catalog_model else None,
                context_window=record.context_window or (
                    catalog_model.context_length if catalog_model else None
                ),
            )
        )
    _sort_newest_first(out, effective_dates)
    log_event(
        "provider_models_curated",
        protocol=protocol,
        listed=len(seen),
        kept=len(out),
        dropped_retired=dropped_retired,
        dropped_catalog=dropped_catalog,
        dropped_snapshots=dropped_snapshots,
        dropped_non_chat=dropped_non_chat,
        dropped_uncatalogued=dropped_uncatalogued,
    )
    return out


def _drop_uncatalogued(
    entries: list[tuple[EndpointModel, CatalogModel | None]],
) -> tuple[list[tuple[EndpointModel, CatalogModel | None]], int]:
    """Drop catalog-unknown models where the catalog covers the endpoint.

    A custom endpoint (nothing catalog-known) keeps them all. For a catalog
    provider they are dropped once the catalog-known models are at least
    twice their number: such a catalog evidently describes what the provider
    serves for chat, and an uncatalogued id is a specialty endpoint or an
    alias it leaves out on purpose. Returns the kept entries and the count
    dropped.
    """
    known = sum(1 for _record, catalog_model in entries if catalog_model is not None)
    unknown = len(entries) - known
    if known < 2 * unknown:
        return entries, 0
    return [entry for entry in entries if entry[1] is not None], unknown


def _snapshot_base(model_id: str) -> str | None:
    """The ``base`` alias of a dated snapshot id, ``None`` for other ids.

    The suffix must parse as a real calendar date, so ``m-2026-13-45``
    stays a plain model id.
    """
    match = _SNAPSHOT_RE.match(model_id)
    if match is None:
        return None
    try:
        date.fromisoformat(match.group("date"))
    except ValueError:
        return None
    return match.group("base")


def _qualifier_base(model_id: str) -> str | None:
    """The base id of a lettered qualifier variant, ``None`` otherwise.

    A trailing ``@region`` marker is ignored first (``requesty/…-0731@eu``).
    Only a lettered final ``-`` segment marks a same-generation variant
    (``-pro``, ``-highspeed``); digit-only segments (``5``, ``0813``, ISO
    dates) are newer generations or snapshots, not variants.
    """
    base, separator, suffix = model_id.rsplit("@", 1)[0].rpartition("-")
    if not separator or _ASCII_LETTER_RE.search(suffix) is None:
        return None
    return base


def _resolve_catalog_model(
    model_id: str, catalog_by_id: Mapping[str, CatalogModel]
) -> CatalogModel | None:
    """The catalog record for ``model_id``.

    Own record first. A dated snapshot without one inherits its alias's
    full record; a qualifier variant without one inherits only its base's
    lifecycle (deprecated flag, family, release date) - never the base's
    display name or reasoning metadata.
    """
    catalog_model = catalog_by_id.get(model_id)
    if catalog_model is not None:
        return catalog_model
    snapshot = _snapshot_base(model_id)
    if snapshot is not None:
        inherited = catalog_by_id.get(snapshot)
        if inherited is not None:
            return inherited
    qualifier = _qualifier_base(model_id)
    if qualifier is not None:
        inherited = catalog_by_id.get(qualifier)
        if inherited is not None:
            return replace(
                inherited,
                id=model_id,
                name=None,
                reasoning=False,
                reasoning_options=(),
                tool_call=None,
                context_length=None,
                text_chat=None,
            )
    return None


def _is_non_chat_id(model_id: str) -> bool:
    """Whether an id names a non-chat product line.

    The id is lowercased and split on non-alphanumeric runs; every full
    segment is compared against the word list.
    """
    segments = re.split(r"[^a-z0-9]+", model_id.lower())
    return any(segment in _NON_CHAT_WORDS for segment in segments)


def _curate_catalog_models(
    catalog_models: Sequence[CatalogModel],
    catalog_by_id: Mapping[str, CatalogModel],
    *,
    retained: frozenset[str] = frozenset(),
) -> list[DiscoveredModel]:
    """Curate the catalog fallback list with the same rules."""
    usable = [
        model
        for model in catalog_models
        if (not _catalog_blocked(model) or model.id in retained)
        and not _is_non_chat_id(model.id)
    ]
    folded = _fold_superseded(
        [(None, model) for model in usable], catalog_by_id, retained=retained
    )
    effective_dates = {
        catalog_model.id: _effective_release_date(
            catalog_model.id, catalog_model, catalog_by_id
        )
        for _record, catalog_model in folded
    }
    out = []
    for _record, catalog_model in folded:
        reasoning, reasoning_options = _reasoning_metadata(
            catalog_model.id, catalog_model, catalog_by_id, retained=retained
        )
        out.append(
            DiscoveredModel(
                id=catalog_model.id,
                name=catalog_model.name,
                reasoning=reasoning,
                reasoning_options=reasoning_options,
                source="catalog",
                release_date=catalog_model.release_date,
                context_window=catalog_model.context_length,
            )
        )
    _sort_newest_first(out, effective_dates)
    return out


def _catalog_blocked(catalog_model: CatalogModel | None) -> bool:
    """Whether catalog metadata disqualifies a model from chat selection."""
    if catalog_model is None:
        return False
    return (
        catalog_model.deprecated
        or catalog_model.tool_call is False
        or catalog_model.text_chat is False
    )


def _fold_superseded(
    entries: list[tuple[Any, CatalogModel | None]],
    catalog_by_id: Mapping[str, CatalogModel],
    *,
    retained: frozenset[str] = frozenset(),
) -> list[tuple[Any, CatalogModel | None]]:
    """Fold each catalog family to its newest served release.

    Entries whose catalog record states both family and release date are
    dropped when a newer effective release of the same family is also in
    the list (equal dates stay - aliases, dated snapshots and qualifier
    variants of the same generation share their date). Entries without
    family or release metadata always stay, and so do the ids in
    ``retained``.
    """
    newest: dict[str, str] = {}
    for record, catalog_model in entries:
        if not _dated_family(catalog_model):
            continue
        effective = _effective_release_date(
            _entry_id(record, catalog_model), catalog_model, catalog_by_id
        )
        if effective is None:
            continue
        current = newest.get(catalog_model.family)
        if current is None or effective > current:
            newest[catalog_model.family] = effective
    out: list[tuple[Any, CatalogModel | None]] = []
    for record, catalog_model in entries:
        if _dated_family(catalog_model):
            entry_id = _entry_id(record, catalog_model)
            if entry_id in retained:
                out.append((record, catalog_model))
                continue
            effective = _effective_release_date(
                entry_id, catalog_model, catalog_by_id
            )
            if effective is not None and effective < newest[catalog_model.family]:
                continue
        out.append((record, catalog_model))
    return out


def _dated_family(catalog_model: CatalogModel | None) -> bool:
    """Whether the record states both family and release date."""
    return (
        catalog_model is not None
        and bool(catalog_model.family)
        and bool(catalog_model.release_date)
    )


def _entry_id(record: Any, catalog_model: CatalogModel) -> str:
    """The model id of a fold entry (endpoint record or catalog-only)."""
    return record.id if record is not None else catalog_model.id


def _effective_release_date(
    model_id: str,
    catalog_model: CatalogModel | None,
    catalog_by_id: Mapping[str, CatalogModel],
) -> str | None:
    """The release date a model folds and sorts by.

    A qualifier variant shares its base's release date when both land in
    one catalog family, so a same-generation variant can neither fold its
    base nor sort ahead of it, and older generations fold together with
    their variants. Everything else keeps its own record's date.
    """
    if catalog_model is None or not catalog_model.family:
        return None if catalog_model is None else catalog_model.release_date
    qualifier = _qualifier_base(model_id)
    if qualifier is not None:
        base = catalog_by_id.get(qualifier)
        if (
            base is not None
            and base.family == catalog_model.family
            and base.release_date
        ):
            return base.release_date
    return catalog_model.release_date


def _sort_newest_first(
    models: list[DiscoveredModel], effective_dates: Mapping[str, str | None]
) -> None:
    """Order by effective release date descending (unknown dates last), then id."""
    models.sort(key=lambda model: model.id)
    models.sort(key=lambda model: effective_dates.get(model.id) or "", reverse=True)


# ---- error mapping ---------------------------------------------------------


def _listing_error(protocol: str, status: int) -> SnowError:
    if status in (401, 403):
        return SnowError(
            "model_auth_failed",
            f"The endpoint rejected the credentials while listing models (HTTP {status}).",
            next_steps=("Check the API key and base URL, then retry the fetch.",),
            details={"protocol": protocol, "status_code": status},
        )
    if status == 429:
        return SnowError(
            "model_rate_limited",
            "The endpoint rate limited the model listing request (HTTP 429).",
            next_steps=("Retry after a short wait.",),
            details={"protocol": protocol, "status_code": status},
        )
    if status == 404:
        return SnowError(
            "model_list_unavailable",
            "The endpoint does not expose a model listing route (HTTP 404).",
            next_steps=(
                "Continue with the catalog model list, or fill in model ids manually.",
            ),
            details={"protocol": protocol, "status_code": status},
        )
    return SnowError(
        "model_request_failed",
        f"The model listing request failed (HTTP {status}).",
        next_steps=("Check the base URL and network reachability, then retry.",),
        details={"protocol": protocol, "status_code": status},
    )


def _listing_exception_error(protocol: str, err: BaseException) -> SnowError:
    """Map an SDK/transport exception from the listing call to a SnowError."""
    status = getattr(err, "status_code", None)
    if isinstance(status, int):
        return _listing_error(protocol, status)
    log_event("provider_models_list_failed", protocol=protocol, category=type(err).__name__)
    return SnowError(
        "model_request_failed",
        "The model listing request could not reach the endpoint.",
        next_steps=("Check the base URL and network reachability, then retry.",),
        details={"protocol": protocol, "category": type(err).__name__},
    )


async def _aclose_quietly(client: Any) -> None:
    """Close a listing client without raising."""
    import inspect

    try:
        result = client.aclose() if hasattr(client, "aclose") else client.close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - teardown must not mask the outcome
        pass
