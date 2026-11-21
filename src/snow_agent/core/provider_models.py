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
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import SnowError
from .logutil import log_event
from .model_adapter import _anthropic_base_url
from .provider_catalog import CatalogModel

#: HTTP timeouts (seconds) for the listing requests.
_LISTING_TIMEOUT = 30.0
_LISTING_CONNECT_TIMEOUT = 10.0


@dataclass(frozen=True)
class DiscoveredModel:
    """One model a provider serves, with catalog metadata where known."""

    id: str
    name: str | None
    reasoning: bool
    reasoning_options: tuple[Mapping[str, Any], ...]
    source: str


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
) -> list[str]:
    """Model ids served by the provider's own listing endpoint.

    Raises :class:`SnowError` (``model_auth_failed``, ``model_rate_limited``,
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
    ids = [
        str(model.id)
        for model in getattr(page, "data", None) or ()
        if isinstance(getattr(model, "id", None), str) and model.id
    ]
    log_event("provider_models_listed", protocol=protocol, count=len(ids))
    return ids


async def discover_models(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    catalog_models: Sequence[CatalogModel] = (),
    headers: Mapping[str, str] | None = None,
) -> list[DiscoveredModel]:
    """Discover the provider's models, preferring the live endpoint.

    The endpoint listing wins when it answers; catalog entries enrich
    those ids with reasoning metadata. The catalog list is served as a
    fallback only when the endpoint exposes no listing route or could not
    be reached (``model_list_unavailable`` / ``model_request_failed``),
    marked with source ``"catalog"``. Credential and rate-limit failures
    surface immediately - a wrong key must not silently succeed on the
    catalog list. Without any usable source the endpoint error surfaces.
    """
    live_ids: list[str] | None = None
    failure: SnowError | None = None
    try:
        live_ids = await list_endpoint_models(
            protocol=protocol, base_url=base_url, api_key=api_key, headers=headers
        )
    except SnowError as err:
        failure = err
    catalog_by_id = {model.id: model for model in catalog_models}
    if live_ids is not None:
        out: list[DiscoveredModel] = []
        for model_id in sorted(set(live_ids)):
            catalog_model = catalog_by_id.get(model_id)
            out.append(
                DiscoveredModel(
                    id=model_id,
                    name=catalog_model.name if catalog_model else None,
                    reasoning=catalog_model.reasoning if catalog_model else False,
                    reasoning_options=(
                        catalog_model.reasoning_options if catalog_model else ()
                    ),
                    source="endpoint",
                )
            )
        return out
    fallback_allowed = failure is not None and failure.code in (
        "model_list_unavailable",
        "model_request_failed",
    )
    usable = [model for model in catalog_models if not model.deprecated]
    if fallback_allowed and usable:
        log_event("provider_models_catalog_fallback", protocol=protocol, count=len(usable))
        return [
            DiscoveredModel(
                id=model.id,
                name=model.name,
                reasoning=model.reasoning,
                reasoning_options=model.reasoning_options,
                source="catalog",
            )
            for model in usable
        ]
    assert failure is not None
    raise failure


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
