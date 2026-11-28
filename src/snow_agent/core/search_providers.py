"""Search provider components behind the built-in agent's WebSearch tool.

A provider is a small stateless description: where its search endpoint lives,
how one request is built and how its response is normalised into the
provider-independent result shape (``title`` / ``url`` / ``snippet``). The
transport (deadlines, size cap, the stop abort, status mapping) and the
default-then-failover sequencing live in
:mod:`~snow_agent.core.web_search`, so adding a search service means adding
one class and registering it in :data:`SEARCH_PROVIDERS`; the WebSearch
contract, the configuration shape and the other providers stay untouched.

This module imports the standard library only at import time: the CLI help
renders the supported-provider list from the registry, and reading help must
not load the HTTP stack.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Longest snippet returned per result; providers return more.
SNIPPET_CHARS = 1000


class ProviderResponseError(Exception):
    """The provider answered with a body that is not a search result list."""


@dataclass(frozen=True)
class SearchRequest:
    """One provider request: the headers carry the credential, the body the query."""

    headers: dict[str, str]
    body: dict[str, Any]


class SearchProvider:
    """Base class of one search service component.

    ``request`` builds the call for ``query`` asking for at most ``limit``
    results; ``results`` normalises a decoded response body. Neither touches
    the network: the key only ever appears in the returned headers.
    """

    #: Stable id used in the configuration, the CLI and the tool results.
    id: str = ""
    #: Display name.
    name: str = ""
    #: Where the user creates an API key.
    key_url: str = ""
    #: The name the provider documents for its key (a hint, never read from the
    #: environment).
    key_hint: str = ""
    #: Search endpoint. An instance attribute so tests can point it elsewhere.
    endpoint: str = ""

    def request(self, query: str, limit: int, api_key: str) -> SearchRequest:
        raise NotImplementedError

    def results(self, payload: Any) -> list[dict[str, Any]]:
        raise NotImplementedError


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _result(item: dict[str, Any], *, text_keys: tuple[str, ...]) -> dict[str, Any] | None:
    """One normalised result from a provider item, or ``None`` without a URL."""
    url = _text(item.get("url"))
    if not url:
        return None
    snippet = next((text for text in (_text(item.get(key)) for key in text_keys) if text), "")
    highlights = item.get("highlights")
    if not snippet and isinstance(highlights, list):
        snippet = "\n".join(_text(part) for part in highlights if _text(part))
    out: dict[str, Any] = {
        "title": _text(item.get("title")) or url,
        "url": url,
        "snippet": snippet[:SNIPPET_CHARS],
    }
    published = _text(item.get("publishedDate") or item.get("published_date"))
    if published:
        out["published_date"] = published
    return out


def _result_items(payload: Any) -> list[Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ProviderResponseError("the response has no 'results' list")
    return payload["results"]


class ExaProvider(SearchProvider):
    """Exa search (``POST https://api.exa.ai/search``)."""

    id = "exa"
    name = "Exa"
    key_url = "https://dashboard.exa.ai/api-keys"
    key_hint = "EXA_API_KEY"
    endpoint = "https://api.exa.ai/search"

    def request(self, query: str, limit: int, api_key: str) -> SearchRequest:
        return SearchRequest(
            headers={"Authorization": f"Bearer {api_key}"},
            body={
                "query": query,
                "numResults": limit,
                "contents": {"text": {"maxCharacters": SNIPPET_CHARS}},
            },
        )

    def results(self, payload: Any) -> list[dict[str, Any]]:
        out = []
        for item in _result_items(payload):
            if isinstance(item, dict):
                result = _result(item, text_keys=("text", "summary"))
                if result is not None:
                    out.append(result)
        return out


class TavilyProvider(SearchProvider):
    """Tavily search (``POST https://api.tavily.com/search``)."""

    id = "tavily"
    name = "Tavily"
    key_url = "https://app.tavily.com/home"
    key_hint = "TAVILY_API_KEY"
    endpoint = "https://api.tavily.com/search"

    def request(self, query: str, limit: int, api_key: str) -> SearchRequest:
        return SearchRequest(
            headers={"Authorization": f"Bearer {api_key}"},
            body={"query": query, "max_results": limit},
        )

    def results(self, payload: Any) -> list[dict[str, Any]]:
        out = []
        for item in _result_items(payload):
            if isinstance(item, dict):
                result = _result(item, text_keys=("content",))
                if result is not None:
                    out.append(result)
        return out


#: Every connected search service, keyed by id. Registration here is all it
#: takes to open a provider: the CLI, the slash command and WebSearch read
#: this table.
SEARCH_PROVIDERS: dict[str, SearchProvider] = {
    provider.id: provider for provider in (ExaProvider(), TavilyProvider())
}


def supported_provider_ids() -> tuple[str, ...]:
    """Ids of the connected search providers, in registration order."""
    return tuple(SEARCH_PROVIDERS)


__all__ = [
    "SNIPPET_CHARS",
    "SEARCH_PROVIDERS",
    "ExaProvider",
    "ProviderResponseError",
    "SearchProvider",
    "SearchRequest",
    "TavilyProvider",
    "supported_provider_ids",
]
