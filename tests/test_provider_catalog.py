"""Offline tests for the models.dev provider catalog.

The HTTP transport is replaced by an injected ``fetch`` callable, so no
network access happens; cache files land in the isolated per-test config
directory provided by the ``snow_config`` fixture.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import provider_catalog
from snow_agent.core.errors import SnowError
from snow_agent.core.provider_catalog import ProviderCatalog, load_catalog


def _doc(providers: dict[str, Any]) -> dict[str, Any]:
    """A catalog document: the live api.json is a flat map keyed by provider id."""
    return providers


FAKE_DOC = _doc(
    {
        "zhipu": {
            "name": "Zhipu GLM",
            "api": "https://open.bigmodel.cn/api/paas/v4",
            "env": ["ZHIPUAI_API_KEY"],
            "doc": "https://docs.z.ai",
            "models": {
                "glm-4.6": {
                    "name": "GLM-4.6",
                    "reasoning": False,
                    "tool_call": True,
                    "status": "deprecated",
                },
                "glm-4.7": {
                    "name": "GLM-4.7",
                    "reasoning": True,
                    "reasoning_options": [
                        {"type": "toggle"},
                        {"type": "effort", "values": ["low", "high"]},
                    ],
                    "tool_call": True,
                    "limit": {"context": 131072, "output": 16384},
                },
            },
        },
        "minimax-anthropic": {
            "name": "MiniMax (Anthropic)",
            "api": "https://api.minimaxi.com/anthropic",
            "env": ["MINIMAX_API_KEY", "MINIMAX_GROUP_ID"],
            "models": {
                "MiniMax-M3.1-flash": {
                    "reasoning": True,
                    "reasoning_options": [{"type": "budget_tokens", "min": 1024}],
                }
            },
        },
        "noapi": {"name": "No Public API", "models": {"m1": {"reasoning": False}}},
    }
)


class FetchCounter:
    """Injected fetch that serves one document and counts the calls."""

    def __init__(self, doc: Any = FAKE_DOC) -> None:
        self.doc = doc
        self.urls: list[str] = []
        self.calls = 0

    def __call__(self, url: str) -> Any:
        self.calls += 1
        self.urls.append(url)
        if isinstance(self.doc, BaseException):
            raise self.doc
        return self.doc


# ---- catalog view ----------------------------------------------------------------


def test_providers_list_only_api_backed_and_sorted() -> None:
    providers = ProviderCatalog(FAKE_DOC).providers()
    assert [item.id for item in providers] == ["minimax-anthropic", "zhipu"]
    zhipu = providers[1]
    assert zhipu.name == "Zhipu GLM"
    assert zhipu.api_base == "https://open.bigmodel.cn/api/paas/v4"
    assert zhipu.env_var == "ZHIPUAI_API_KEY"
    assert zhipu.doc_url == "https://docs.z.ai"
    assert zhipu.protocol == "openai"
    assert providers[0].protocol == "anthropic"  # /anthropic in the api path
    assert providers[0].env_var == "MINIMAX_API_KEY"  # first of the env list


def test_provider_lookup_missing_or_without_api_is_none() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    assert catalog.provider("zhipu") is not None
    assert catalog.provider("noapi") is None
    assert catalog.provider("missing") is None


def test_models_for_sorted_with_metadata_and_deprecation() -> None:
    models = ProviderCatalog(FAKE_DOC).models_for("zhipu")
    assert [item.id for item in models] == ["glm-4.6", "glm-4.7"]
    newest = models[1]
    assert newest.name == "GLM-4.7"
    assert newest.reasoning is True
    assert newest.tool_call is True
    assert newest.context_length == 131072
    assert newest.deprecated is False
    assert newest.reasoning_options == (
        {"type": "toggle"},
        {"type": "effort", "values": ["low", "high"]},
    )
    assert models[0].deprecated is True
    assert models[0].reasoning_options == ()


# ---- load_catalog caching ----------------------------------------------------------


def test_load_catalog_fetches_once_then_serves_cache(snow_config: Path) -> None:
    counter = FetchCounter()
    catalog = load_catalog(fetch=counter)
    assert counter.calls == 1
    assert counter.urls == [provider_catalog.DEFAULT_CATALOG_URL]
    assert [item.id for item in catalog.providers()] == ["minimax-anthropic", "zhipu"]
    # A second load within the TTL does not fetch again.
    again = load_catalog(fetch=counter)
    assert counter.calls == 1
    assert [item.id for item in again.providers()] == ["minimax-anthropic", "zhipu"]


def test_cache_file_written_with_owner_only_permissions(snow_config: Path) -> None:
    load_catalog(fetch=FetchCounter())
    cache = provider_catalog.catalog_cache_path()
    assert cache.is_file()
    assert (cache.stat().st_mode & 0o777) == 0o600
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert "zhipu" in payload["catalog"]


def test_env_override_changes_the_fetched_url(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = FetchCounter()
    monkeypatch.setenv(provider_catalog.CATALOG_URL_ENV, "https://catalog.example/api.json")
    load_catalog(fetch=counter)
    assert counter.urls == ["https://catalog.example/api.json"]


def test_stale_cache_is_refreshed(snow_config: Path) -> None:
    counter = FetchCounter()
    load_catalog(fetch=counter)
    cache = provider_catalog.catalog_cache_path()
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["fetched_at"] = time.time() - provider_catalog.CATALOG_TTL_SECONDS - 60
    cache.write_text(json.dumps(payload), encoding="utf-8")
    load_catalog(fetch=counter)
    assert counter.calls == 2


def test_fetch_failure_with_stale_cache_serves_stale(snow_config: Path) -> None:
    load_catalog(fetch=FetchCounter())
    # Age the cache past the TTL so a refresh is attempted.
    cache = provider_catalog.catalog_cache_path()
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["fetched_at"] = time.time() - provider_catalog.CATALOG_TTL_SECONDS - 60
    cache.write_text(json.dumps(payload), encoding="utf-8")
    counter = FetchCounter(doc=RuntimeError("network down"))
    catalog = load_catalog(fetch=counter)
    assert counter.calls == 1
    assert [item.id for item in catalog.providers()] == ["minimax-anthropic", "zhipu"]


def test_fetch_failure_without_cache_raises(snow_config: Path) -> None:
    counter = FetchCounter(doc=RuntimeError("network down"))
    with pytest.raises(SnowError) as exc:
        load_catalog(fetch=counter)
    assert exc.value.code == "provider_catalog_unavailable"


def test_broken_cache_is_ignored(snow_config: Path) -> None:
    cache = provider_catalog.catalog_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("{not json", encoding="utf-8")
    counter = FetchCounter()
    load_catalog(fetch=counter)
    assert counter.calls == 1


@pytest.mark.parametrize(
    "doc",
    [
        {"nope": True},  # no provider records
        {},  # empty document
        # A wrapper-shaped document must not load as a provider named "providers".
        {"providers": {"zhipu": {"name": "Zhipu GLM", "api": "https://api.example/v1"}}},
        {"zhipu": {"name": "Zhipu GLM"}},  # no API-backed provider at all
    ],
)
def test_invalid_fetched_document_counts_as_failure(
    snow_config: Path, doc: dict[str, Any]
) -> None:
    counter = FetchCounter(doc=doc)
    with pytest.raises(SnowError) as exc:
        load_catalog(fetch=counter)
    assert exc.value.code == "provider_catalog_unavailable"


def test_force_refetch_even_when_fresh(snow_config: Path) -> None:
    counter = FetchCounter()
    load_catalog(fetch=counter)
    load_catalog(fetch=counter, force=True)
    assert counter.calls == 2
