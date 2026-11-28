"""WebSearch orchestration: the default provider first, then failover.

One :func:`run_search` call is provider-independent. It reads the current
search configuration (so a provider added inside a running session is used
at once), tries the default provider and, when that provider fails with a
service fault, the remaining configured providers in configuration order.
Every provider answers through the same normalised result shape.

A provider failure is classified by :func:`classify_status` or by the
transport. Service faults switch to the next provider: ``rate_limited``,
``auth_failed``, ``quota_exhausted``, ``unreachable`` and ``server_error``.
An empty result list is a success and a rejected query (``invalid_request``)
is the caller's problem to fix, so neither triggers a switch. A successful
switch is visible in the result (the provider that answered plus every
provider that failed before it, with its category); when all of them fail,
the error lists each provider's category and recovery step.

Stopping the turn raises :class:`~snow_agent.core.web_http.WebAborted` at
the next check, so no further provider is tried. Queries, result texts and
keys never reach the log: events carry the provider id, the failure category
and the status code only.
"""

from __future__ import annotations

import time
from typing import Any

from .errors import SnowError
from .logutil import log_event
from .search_config import (
    SearchConfig,
    SearchProviderEntry,
    effective_default,
    load_search_config,
    read_search_key,
)
from .search_providers import SEARCH_PROVIDERS, ProviderResponseError, SearchProvider
from .web_http import AbortScope, WebHttpError, post_json

#: Most results one WebSearch call returns (the tool's ``limit`` maximum).
MAX_SEARCH_RESULTS = 10
#: Results requested when the model gives no ``limit``.
DEFAULT_SEARCH_RESULTS = 5
#: Longest query accepted, in characters.
MAX_QUERY_CHARS = 512
#: Largest search response body read from a provider.
MAX_SEARCH_RESPONSE_BYTES = 2 * 1024 * 1024

CATEGORY_RATE_LIMITED = "rate_limited"
CATEGORY_AUTH_FAILED = "auth_failed"
CATEGORY_QUOTA_EXHAUSTED = "quota_exhausted"
CATEGORY_UNREACHABLE = "unreachable"
CATEGORY_SERVER_ERROR = "server_error"
#: A rejected query; the one failure category that is not a service fault.
CATEGORY_INVALID_REQUEST = "invalid_request"

#: Categories that make WebSearch try the next configured provider.
FAILOVER_CATEGORIES = frozenset(
    {
        CATEGORY_RATE_LIMITED,
        CATEGORY_AUTH_FAILED,
        CATEGORY_QUOTA_EXHAUSTED,
        CATEGORY_UNREACHABLE,
        CATEGORY_SERVER_ERROR,
    }
)

#: Transport categories (:mod:`~snow_agent.core.web_http`) as search failures.
#: A provider that times out counts as unreachable; a malformed endpoint
#: means the provider could not be used at all.
_TRANSPORT_CATEGORY = {
    "timeout": CATEGORY_UNREACHABLE,
    "unreachable": CATEGORY_UNREACHABLE,
    "invalid_url": CATEGORY_SERVER_ERROR,
}

_RECOVERY: dict[str, str] = {
    CATEGORY_RATE_LIMITED: "the provider throttled the request; retry after a short wait.",
    CATEGORY_AUTH_FAILED: "the provider rejected the API key; replace it with"
    " 'snow-agent agent search add --provider {id} --api-key-stdin'.",
    CATEGORY_QUOTA_EXHAUSTED: "the account's quota or credits are used up; top up or"
    " upgrade the plan at {url}.",
    CATEGORY_UNREACHABLE: "the provider did not answer; check network access to it, then retry.",
    CATEGORY_SERVER_ERROR: "the provider service failed; retry later.",
    CATEGORY_INVALID_REQUEST: "the provider refused the query; rewrite it with shorter,"
    " plain keywords.",
}


def attempt_order(config: SearchConfig) -> list[SearchProviderEntry]:
    """Configured providers with the default first, the rest in configuration order."""
    default = effective_default(config)
    return sorted(config.entries, key=lambda entry: entry.id != default)


def classify_status(status: int) -> str:
    """The failure category of one non-2xx provider status."""
    if status in (401, 403):
        return CATEGORY_AUTH_FAILED
    if status == 429:
        return CATEGORY_RATE_LIMITED
    # Exa answers 402 and Tavily 432/433 when the account has nothing left.
    if status in (402, 432, 433):
        return CATEGORY_QUOTA_EXHAUSTED
    if status in (400, 422):
        return CATEGORY_INVALID_REQUEST
    return CATEGORY_SERVER_ERROR


def _failure(
    provider: SearchProvider, category: str, status: int | None, detail: str
) -> dict[str, Any]:
    return {
        "provider": provider.id,
        "category": category,
        "status_code": status,
        "detail": detail,
        "next_step": _RECOVERY[category].format(id=provider.id, url=provider.key_url),
    }


def _error(code: str, message: str, next_steps: list[str], **extra: Any) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if next_steps:
        error["next_steps"] = next_steps
    error.update(extra)
    return {"ok": False, "error": error}


def _setup_steps() -> list[str]:
    ids = ", ".join(SEARCH_PROVIDERS)
    return [
        f"Run 'snow-agent agent search list' to see the supported search providers ({ids}).",
        "Configure one: snow-agent agent search add --provider ID --api-key-stdin"
        " (the key on standard input), or --api-key-file PATH.",
        "Inside agent chat, run '/search add ID' to configure one without leaving the session.",
    ]


def run_search(
    query: str,
    limit: int,
    *,
    scope: AbortScope,
    config_path: Any = None,
) -> dict[str, Any]:
    """Search through the configured providers; returns a tool result envelope.

    The envelope is ``{"ok": True, "data": {query, provider, results,
    fell_back, failed}}`` on success. Failures carry ``web_search_unconfigured``
    (with setup steps), ``web_search_rejected`` (the query was refused; no
    other provider is tried), ``web_search_failed`` (every provider failed;
    ``error.failures`` lists each one) or the configuration error code.
    :class:`~snow_agent.core.web_http.WebAborted` propagates when the user
    stops the turn.
    """
    try:
        config = load_search_config(config_path)
    except SnowError as err:
        return _error(err.code, err.message, list(err.next_steps))
    order = attempt_order(config)
    if not order:
        return _unconfigured(config)
    failures: list[dict[str, Any]] = []
    for entry in order:
        scope.check()  # a stopped turn never reaches the next provider
        provider = SEARCH_PROVIDERS[entry.id]
        started = time.monotonic()
        failure, results = _try_provider(provider, entry, query, limit, scope)
        log_event(
            "agent_web_search",
            provider=provider.id,
            ok=failure is None,
            category=None if failure is None else failure["category"],
            status_code=None if failure is None else failure["status_code"],
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        if failure is None:
            return {
                "ok": True,
                "data": {
                    "query": query,
                    "provider": provider.id,
                    "results": results,
                    "fell_back": bool(failures),
                    "failed": failures,
                }
            }
        if failure["category"] == CATEGORY_INVALID_REQUEST:
            return _error(
                "web_search_rejected",
                f"Search provider {provider.id} rejected the query"
                f" (HTTP {failure['status_code']}).",
                ["Rewrite the query (shorter, plain keywords) and call WebSearch again."],
                provider=provider.id,
                failures=[*failures, failure],
            )
        failures.append(failure)
    return _all_failed(failures)


def _try_provider(
    provider: SearchProvider,
    entry: SearchProviderEntry,
    query: str,
    limit: int,
    scope: AbortScope,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Run one provider attempt as ``(failure, results)``; exactly one of them is empty.

    ``failure`` is the provider's failure record (category, status, recovery
    step); ``results`` is the normalised result list on success.
    """
    try:
        api_key = read_search_key(entry)
    except SnowError:
        # An unreadable key is a credential problem: say so without the key.
        return (
            _failure(
                provider,
                CATEGORY_AUTH_FAILED,
                None,
                "the configured API key is missing, blank or unreadable.",
            ),
            [],
        )
    request = provider.request(query, limit, api_key)
    try:
        status, payload = post_json(
            provider.endpoint,
            headers=request.headers,
            body=request.body,
            scope=scope,
            max_bytes=MAX_SEARCH_RESPONSE_BYTES,
        )
    except WebHttpError as err:
        category = _TRANSPORT_CATEGORY.get(err.category, CATEGORY_SERVER_ERROR)
        return _failure(provider, category, None, err.message), []
    if not 200 <= status < 300:
        return _failure(provider, classify_status(status), status, f"HTTP {status}."), []
    try:
        return None, provider.results(payload)
    except (ProviderResponseError, AttributeError, TypeError):
        return (
            _failure(
                provider, CATEGORY_SERVER_ERROR, status, "the response was not a result list."
            ),
            [],
        )


def _unconfigured(config: SearchConfig) -> dict[str, Any]:
    message = (
        "No search provider is configured. WebSearch needs an API key for one of:"
        f" {', '.join(SEARCH_PROVIDERS)}."
    )
    if config.unknown_ids:
        message += (
            " The search configuration lists provider id(s) without a connected"
            f" component: {', '.join(config.unknown_ids)}."
        )
    return _error("web_search_unconfigured", message, _setup_steps())


def _all_failed(failures: list[dict[str, Any]]) -> dict[str, Any]:
    steps = [
        f"{item['provider']}: {item['category']} - {item['next_step']}" for item in failures
    ]
    steps.append("Run 'snow-agent agent search list' to review the configured providers.")
    return _error(
        "web_search_failed",
        "Every configured search provider failed.",
        steps,
        failures=failures,
    )


__all__ = [
    "CATEGORY_AUTH_FAILED",
    "CATEGORY_INVALID_REQUEST",
    "CATEGORY_QUOTA_EXHAUSTED",
    "CATEGORY_RATE_LIMITED",
    "CATEGORY_SERVER_ERROR",
    "CATEGORY_UNREACHABLE",
    "DEFAULT_SEARCH_RESULTS",
    "FAILOVER_CATEGORIES",
    "MAX_QUERY_CHARS",
    "MAX_SEARCH_RESULTS",
    "attempt_order",
    "classify_status",
    "run_search",
]
