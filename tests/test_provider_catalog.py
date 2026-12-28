"""Offline tests for the models.dev provider catalog.

The HTTP transport is replaced by an injected ``fetch`` callable, so no
network access happens; cache files land in the isolated per-test config
directory provided by the ``snow_config`` fixture.
"""

from __future__ import annotations

import io
import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import assert_private
from snow_agent.core import provider_catalog
from snow_agent.core.errors import SnowError
from snow_agent.core.provider_catalog import (
    CATALOG_RETRY_SECONDS,
    CATALOG_TTL_SECONDS,
    CatalogDownload,
    ProviderCatalog,
    load_catalog,
    load_provider_endpoints,
    read_cached_catalog,
    responses_base_urls,
)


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
        "openai": {
            "name": "OpenAI",
            "npm": "@ai-sdk/openai",
            "env": ["OPENAI_API_KEY"],
            "doc": "https://platform.openai.com/docs",
            "models": {"gpt-4.1": {"name": "GPT-4.1", "reasoning": False}},
        },
        "anthropic": {
            "name": "Anthropic",
            "npm": "@ai-sdk/anthropic",
            "env": ["ANTHROPIC_API_KEY"],
            "doc": "https://docs.anthropic.com",
            "models": {"claude-sonnet": {"name": "Claude Sonnet", "reasoning": True}},
        },
        "google": {
            "name": "Google",
            "npm": "@ai-sdk/google",
            "env": ["GOOGLE_GENERATIVE_AI_API_KEY"],
            "doc": "https://ai.google.dev",
            "api": None,
            "models": {"gemini-flash": {"name": "Gemini Flash", "reasoning": False}},
        },
        "noapi": {"name": "No Public API", "models": {"m1": {"reasoning": False}}},
        "azure": {"name": "Azure", "npm": "@ai-sdk/azure", "env": ["AZURE_API_KEY"]},
    }
)

FAKE_PROVIDER_IDS = [
    "anthropic",
    "google",
    "minimax-anthropic",
    "openai",
    "zhipu",
]

#: Appendix A of the first-party endpoint plan. The bundled table must not grow
#: past this set; a models.dev contract change fails this list first.
BUNDLED_ENDPOINTS = {
    "openai": ("https://api.openai.com/v1", "openai"),
    "anthropic": ("https://api.anthropic.com/v1", "anthropic"),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai", "openai"),
    "xai": ("https://api.x.ai/v1", "openai"),
    "groq": ("https://api.groq.com/openai/v1", "openai"),
    "mistral": ("https://api.mistral.ai/v1", "openai"),
    "cerebras": ("https://api.cerebras.ai/v1", "openai"),
    "deepinfra": ("https://api.deepinfra.com/v1/openai", "openai"),
    "togetherai": ("https://api.together.xyz/v1", "openai"),
    "perplexity": ("https://api.perplexity.ai", "openai"),
    "cohere": ("https://api.cohere.ai/compatibility/v1", "openai"),
    "gitlab": ("https://gitlab.com/api/v4", "openai"),
    "venice": ("https://api.venice.ai/api/v1", "openai"),
    "vercel": ("https://ai-gateway.vercel.sh/v1", "openai"),
    "aihubmix": ("https://aihubmix.com/v1", "openai"),
    "salad-cloud": ("https://ai.salad.cloud/v1", "openai"),
}


class FetchCounter:
    """Injected fetch that serves one outcome and counts the calls.

    The contract is ``fetch(url, etag) -> CatalogDownload``. A plain
    ``doc`` is wrapped as a ``200`` download carrying ``etag``; a
    ``BaseException`` doc is raised; ``download`` delivers a ready-made
    outcome (e.g. a ``304``) and wins over ``doc``.
    """

    def __init__(
        self,
        doc: Any = FAKE_DOC,
        *,
        etag: str | None = None,
        download: CatalogDownload | None = None,
    ) -> None:
        self.doc = doc
        self.etag = etag
        self.download = download
        self.urls: list[str] = []
        self.etags: list[str | None] = []
        self.calls = 0

    def __call__(self, url: str, etag: str | None) -> CatalogDownload:
        self.calls += 1
        self.urls.append(url)
        self.etags.append(etag)
        if isinstance(self.doc, BaseException):
            raise self.doc
        if self.download is not None:
            return self.download
        return CatalogDownload(self.doc, self.etag)


# ---- catalog view ----------------------------------------------------------------


def test_providers_list_only_api_backed_and_sorted() -> None:
    providers = ProviderCatalog(FAKE_DOC).providers()
    assert [item.id for item in providers] == FAKE_PROVIDER_IDS
    by_id = {item.id: item for item in providers}
    zhipu = by_id["zhipu"]
    assert zhipu.name == "Zhipu GLM"
    assert zhipu.api_base == "https://open.bigmodel.cn/api/paas/v4"
    assert zhipu.env_var == "ZHIPUAI_API_KEY"
    assert zhipu.doc_url == "https://docs.z.ai"
    assert zhipu.protocol == "openai"
    minimax = by_id["minimax-anthropic"]
    assert minimax.protocol == "anthropic"  # /anthropic in the api path
    assert minimax.env_var == "MINIMAX_API_KEY"  # first of the env list
    openai = by_id["openai"]
    assert openai.api_base == "https://api.openai.com/v1"
    assert openai.protocol == "openai"
    assert openai.env_var == "OPENAI_API_KEY"
    anthropic = by_id["anthropic"]
    assert anthropic.api_base == "https://api.anthropic.com/v1"
    assert anthropic.protocol == "anthropic"
    google = by_id["google"]
    assert google.api_base == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert google.protocol == "openai"
    assert [item.id for item in ProviderCatalog(FAKE_DOC).models_for("openai")] == ["gpt-4.1"]
    assert [item.id for item in ProviderCatalog(FAKE_DOC).models_for("anthropic")] == [
        "claude-sonnet"
    ]


def test_provider_lookup_missing_or_without_api_is_none() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    assert catalog.provider("zhipu") is not None
    assert catalog.provider("openai") is not None
    assert catalog.provider("noapi") is None
    assert catalog.provider("azure") is None
    assert catalog.provider("missing") is None


# ---- match_endpoint ----------------------------------------------------------------


def test_match_endpoint_hits_id_exactly_then_case_insensitively() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    exact = catalog.match_endpoint("zhipu")
    assert exact is not None
    assert exact.matched_by == "id"
    assert exact.provider.id == "zhipu"
    lowered = catalog.match_endpoint("OpenAI")
    assert lowered is not None
    assert lowered.matched_by == "id"
    assert lowered.provider.id == "openai"
    assert lowered.provider.name == "OpenAI"


def test_match_endpoint_by_base_url_ignores_trailing_slashes() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    match = catalog.match_endpoint(None, "https://open.bigmodel.cn/api/paas/v4/")
    assert match is not None
    assert match.matched_by == "base_url"
    assert match.provider.id == "zhipu"
    # The catalog side is normalized too: query without the slash matches a
    # recorded api_base that carries one, and vice versa.
    again = catalog.match_endpoint(None, "https://api.minimaxi.com/anthropic")
    assert again is not None
    assert again.matched_by == "base_url"
    assert again.provider.id == "minimax-anthropic"


def test_match_endpoint_prefers_id_over_base_url() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    match = catalog.match_endpoint("openai", "https://open.bigmodel.cn/api/paas/v4")
    assert match is not None
    assert match.matched_by == "id"
    assert match.provider.id == "openai"


def test_match_endpoint_without_any_hit_is_none() -> None:
    catalog = ProviderCatalog(FAKE_DOC)
    assert catalog.match_endpoint("missing") is None
    assert catalog.match_endpoint(None, "https://unknown.example/v1") is None
    assert catalog.match_endpoint(None, None) is None
    assert catalog.match_endpoint("missing", "https://unknown.example/v1") is None


def test_match_endpoint_shared_base_url_picks_lowest_id() -> None:
    doc = _doc(
        {
            "relayb": {"name": "Relay B", "api": "https://shared.example/v1"},
            "relaya": {"name": "Relay A", "api": "https://shared.example/v1/"},
        }
    )
    match = ProviderCatalog(doc).match_endpoint(None, "https://shared.example/v1")
    assert match is not None
    assert match.matched_by == "base_url"
    assert match.provider.id == "relaya"  # smallest id in code-point order


def test_match_endpoint_base_url_skips_providers_without_valid_endpoint() -> None:
    doc = _doc(
        {
            "good": {"name": "Good", "api": "https://good.example/v1"},
            # No api and no bundled endpoint: never base-URL matchable.
            "noapi": {"name": "No API", "models": {"m1": {}}},
            # A broken api value disqualifies the provider entirely.
            "badurl": {"name": "Bad URL", "api": "http://plain.example/v1"},
        }
    )
    catalog = ProviderCatalog(doc)
    match = catalog.match_endpoint(None, "https://good.example/v1")
    assert match is not None
    assert match.provider.id == "good"
    assert catalog.match_endpoint(None, "http://plain.example/v1") is None


def test_catalog_api_overrides_bundled_endpoint() -> None:
    catalog = ProviderCatalog(
        {
            "openai": {"name": "OpenAI", "api": "https://proxy.example/v1"},
            "groq": {"name": "Groq", "api": "https://proxy.example/anthropic"},
        }
    )
    openai = catalog.provider("openai")
    assert openai is not None
    assert openai.api_base == "https://proxy.example/v1"
    assert openai.protocol == "openai"
    groq = catalog.provider("groq")
    assert groq is not None
    assert groq.api_base == "https://proxy.example/anthropic"
    assert groq.protocol == "anthropic"


def test_missing_endpoint_is_skipped_and_logged() -> None:
    with _capture_logs() as logs:
        providers = ProviderCatalog(FAKE_DOC).providers()
    assert [item.id for item in providers] == FAKE_PROVIDER_IDS
    text = logs.getvalue()
    assert "provider_catalog_provider_skipped" in text
    assert '"reason": "missing_endpoint"' in text
    assert '"provider": "noapi"' in text
    assert '"provider": "azure"' in text


def test_bundled_endpoints_cover_only_the_contract_ids() -> None:
    loaded = load_provider_endpoints()
    assert set(loaded) <= set(BUNDLED_ENDPOINTS)
    for provider_id, endpoint in loaded.items():
        assert endpoint == BUNDLED_ENDPOINTS[provider_id]
    doc = {
        provider_id: {"name": provider_id, "models": {"m": {}}}
        for provider_id in BUNDLED_ENDPOINTS
    }
    by_id = {item.id: item for item in ProviderCatalog(doc).providers()}
    assert set(by_id) == set(BUNDLED_ENDPOINTS)
    for provider_id, (base_url, protocol) in BUNDLED_ENDPOINTS.items():
        assert by_id[provider_id].api_base == base_url
        assert by_id[provider_id].protocol == protocol
        assert [item.id for item in ProviderCatalog(doc).models_for(provider_id)] == ["m"]


def test_responses_base_urls_lists_only_marked_bundled_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only OpenAI's first-party endpoint is served through the Responses API.
    assert responses_base_urls() == frozenset({"https://api.openai.com/v1"})
    path = tmp_path / "provider_endpoints.yaml"
    path.write_text(
        "openai:\n"
        "  base_url: https://api.openai.com/v1\n"
        "  protocol: openai\n"
        "  wire_api: responses\n"
        "groq:\n"
        "  base_url: https://api.groq.com/openai/v1\n"
        "  protocol: openai\n",
        encoding="utf-8",
    )
    assert responses_base_urls(path) == frozenset({"https://api.openai.com/v1"})
    assert load_provider_endpoints(path) == {
        "openai": ("https://api.openai.com/v1", "openai"),
        "groq": ("https://api.groq.com/openai/v1", "openai"),
    }
    monkeypatch.setattr(provider_catalog, "_CACHED_PROVIDER_ENDPOINTS", None)


def test_damaged_bundled_endpoint_skips_that_provider_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cases = [
        (
            "openai:\n"
            "  base_url: http://example.com/v1\n"
            "  protocol: openai\n"
            "anthropic:\n"
            "  base_url: https://api.anthropic.com/v1\n"
            "  protocol: anthropic\n",
            ["anthropic", "zhipu"],
            "provider_endpoints_entry_skipped",
        ),
        (
            "openai:\n"
            "  base_url: https://api.openai.com/v1\n"
            "  protocol: gemini\n"
            "anthropic:\n"
            "  base_url: https://api.anthropic.com/v1\n"
            "  protocol: anthropic\n",
            ["anthropic", "zhipu"],
            "provider_endpoints_entry_skipped",
        ),
        (
            "openai:\n"
            "  base_url: https://api.openai.com/v1\n"
            "  protocol: openai\n"
            "  wire_api: grpc\n"
            "anthropic:\n"
            "  base_url: https://api.anthropic.com/v1\n"
            "  protocol: anthropic\n",
            ["anthropic", "zhipu"],
            "provider_endpoints_entry_skipped",
            "invalid_wire_api",
        ),
        (
            "openai: https://api.openai.com/v1\n"
            "anthropic:\n"
            "  base_url: https://api.anthropic.com/v1\n"
            "  protocol: anthropic\n",
            ["anthropic", "zhipu"],
            "provider_endpoints_entry_skipped",
        ),
        (":\n  - [\n", ["zhipu"], "provider_endpoints_invalid"),
    ]
    doc = {
        "openai": {"name": "OpenAI", "models": {"m": {}}},
        "anthropic": {"name": "Anthropic", "models": {"m": {}}},
        "zhipu": {"name": "Zhipu", "api": "https://open.bigmodel.cn/api/paas/v4"},
    }
    for case in cases:
        text, expected_ids, event, *reason = case
        path = tmp_path / "provider_endpoints.yaml"
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(provider_catalog, "_CACHED_PROVIDER_ENDPOINTS", None)
        monkeypatch.setattr(provider_catalog, "_PROVIDER_ENDPOINTS_PATH", path)
        with _capture_logs() as logs:
            catalog = ProviderCatalog(doc)
            assert [item.id for item in catalog.providers()] == expected_ids
        captured = logs.getvalue()
        assert event in captured
        if reason:
            assert f'"reason": "{reason[0]}"' in captured
        assert "missing_endpoint" in captured
        if "anthropic" in expected_ids:
            anthropic = catalog.provider("anthropic")
            assert anthropic is not None
            assert anthropic.api_base == "https://api.anthropic.com/v1"
            assert anthropic.protocol == "anthropic"
        assert catalog.provider("openai") is None
        assert catalog.provider("zhipu") is not None


class _capture_logs:
    """Capture snow_agent INFO logs for the duration of the with-block."""

    def __enter__(self) -> io.StringIO:
        self._logger = logging.getLogger("snow_agent")
        self._stream = io.StringIO()
        self._handler = logging.StreamHandler(self._stream)
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._old_level = self._logger.level
        self._logger.setLevel(logging.INFO)
        self._logger.addHandler(self._handler)
        return self._stream

    def __exit__(self, *exc: object) -> None:
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._old_level)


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


def test_models_for_parses_family_release_date_and_text_chat() -> None:
    doc = _doc(
        {
            "p": {
                "name": "P",
                "api": "https://api.p.example/v1",
                "models": {
                    "chat": {
                        "family": "p",
                        "release_date": "2026-08-14",
                        "tool_call": True,
                        "modalities": {
                            "input": ["text", "image"],
                            "output": ["text"],
                        },
                    },
                    "audio-out": {
                        "release_date": "2026-01-01",
                        "modalities": {"input": ["text"], "output": ["text", "audio"]},
                    },
                    "no-modalities": {"family": "p"},
                    "bad-date": {"release_date": "2026-13-45"},
                    "bad-modalities": {"modalities": {"input": "text"}},
                    "bad-family": {"family": 42},
                },
            }
        }
    )
    by_id = {model.id: model for model in ProviderCatalog(doc).models_for("p")}
    chat = by_id["chat"]
    assert chat.family == "p"
    assert chat.release_date == "2026-08-14"
    assert chat.text_chat is True  # vision input is fine; output is text-only
    assert by_id["audio-out"].text_chat is False
    assert by_id["no-modalities"].text_chat is None
    assert by_id["no-modalities"].release_date is None
    assert by_id["bad-date"].release_date is None
    assert by_id["bad-modalities"].text_chat is None
    assert by_id["bad-family"].family is None


# ---- load_catalog caching ----------------------------------------------------------


def _cache_payload() -> dict[str, Any]:
    """The current cache file as a mutable JSON payload."""
    return json.loads(provider_catalog.catalog_cache_path().read_text(encoding="utf-8"))


def _write_cache_payload(payload: dict[str, Any]) -> None:
    provider_catalog.catalog_cache_path().write_text(json.dumps(payload), encoding="utf-8")


def _age_cache(extra_seconds: float = 60) -> float:
    """Age the cache past the TTL; returns the written ``fetched_at``."""
    payload = _cache_payload()
    payload["fetched_at"] = time.time() - CATALOG_TTL_SECONDS - extra_seconds
    _write_cache_payload(payload)
    return payload["fetched_at"]


def test_load_catalog_fetches_once_then_serves_cache(snow_config: Path) -> None:
    counter = FetchCounter()
    catalog = load_catalog(fetch=counter)
    assert counter.calls == 1
    assert counter.urls == [provider_catalog.DEFAULT_CATALOG_URL]
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    # A second load within the TTL does not fetch again.
    again = load_catalog(fetch=counter)
    assert counter.calls == 1
    assert [item.id for item in again.providers()] == FAKE_PROVIDER_IDS


def test_cache_file_written_with_owner_only_permissions(snow_config: Path) -> None:
    load_catalog(fetch=FetchCounter())
    cache = provider_catalog.catalog_cache_path()
    assert cache.is_file()
    assert_private(cache, 0o600)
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
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS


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


# ---- conditional refresh: etag, 304, backoff, offline read ------------------------


def test_etag_from_200_is_persisted_and_sent_on_next_refresh(snow_config: Path) -> None:
    counter = FetchCounter(etag='"v1"')
    load_catalog(fetch=counter)
    payload = _cache_payload()
    assert payload["etag"] == '"v1"'
    assert payload["refresh_failed_at"] is None
    _age_cache()
    load_catalog(fetch=counter)
    assert counter.calls == 2
    assert counter.etags == [None, '"v1"']


def test_304_keeps_cached_document_and_etag_and_renews_age(snow_config: Path) -> None:
    counter = FetchCounter(etag='"v1"')
    load_catalog(fetch=counter)
    stale_fetched_at = _age_cache()
    not_modified = FetchCounter(download=CatalogDownload(None, '"v1"'))
    catalog = load_catalog(fetch=not_modified)
    assert not_modified.calls == 1
    assert not_modified.etags == ['"v1"']
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    payload = _cache_payload()
    assert payload["etag"] == '"v1"'  # kept, not dropped
    assert payload["fetched_at"] > stale_fetched_at  # age renewed
    assert payload["refresh_failed_at"] is None
    assert payload["catalog"] == json.loads(json.dumps(FAKE_DOC))


def test_failed_refresh_records_backoff_and_next_load_skips_network(
    snow_config: Path,
) -> None:
    load_catalog(fetch=FetchCounter())
    stale_fetched_at = _age_cache()
    failing = FetchCounter(doc=RuntimeError("network down"))
    catalog = load_catalog(fetch=failing)
    assert failing.calls == 1
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    payload = _cache_payload()
    assert payload["refresh_failed_at"] is not None
    assert payload["refresh_failed_at"] <= time.time()
    assert payload["fetched_at"] == stale_fetched_at  # preserved
    # Even with the cache aged far past the TTL, the recorded backoff alone
    # keeps the next load offline.
    payload["fetched_at"] = 0
    _write_cache_payload(payload)
    again = load_catalog(fetch=failing)
    assert failing.calls == 1
    assert [item.id for item in again.providers()] == FAKE_PROVIDER_IDS


def test_refresh_is_retried_after_the_backoff_window(snow_config: Path) -> None:
    load_catalog(fetch=FetchCounter(etag='"v1"'))
    _age_cache()
    failing = FetchCounter(doc=RuntimeError("network down"))
    load_catalog(fetch=failing)
    payload = _cache_payload()
    payload["refresh_failed_at"] -= CATALOG_RETRY_SECONDS + 60
    _write_cache_payload(payload)
    retried = FetchCounter(etag='"v2"')
    catalog = load_catalog(fetch=retried)
    assert retried.calls == 1
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    payload = _cache_payload()
    assert payload["etag"] == '"v2"'
    assert payload["refresh_failed_at"] is None


def test_force_bypasses_freshness_and_backoff_but_sends_the_etag(
    snow_config: Path,
) -> None:
    counter = FetchCounter(etag='"v1"')
    load_catalog(fetch=counter)
    payload = _cache_payload()
    payload["refresh_failed_at"] = time.time()  # inside the backoff window
    payload["fetched_at"] = time.time()  # inside the TTL
    _write_cache_payload(payload)
    forced = FetchCounter(etag='"v1"')
    catalog = load_catalog(fetch=forced, force=True)
    assert forced.calls == 1
    assert forced.etags == ['"v1"']
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    assert _cache_payload()["refresh_failed_at"] is None  # successful rewrite


def test_legacy_cache_without_new_keys_is_served_and_refreshed_without_etag(
    snow_config: Path,
) -> None:
    cache = provider_catalog.catalog_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({"fetched_at": time.time(), "catalog": FAKE_DOC}),
        encoding="utf-8",
    )
    counter = FetchCounter()
    catalog = load_catalog(fetch=counter)
    assert counter.calls == 0  # fresh legacy cache is served as-is
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    _age_cache()
    load_catalog(fetch=counter)
    assert counter.calls == 1
    assert counter.etags == [None]  # no etag known -> no If-None-Match
    payload = _cache_payload()
    assert payload["etag"] is None
    assert payload["refresh_failed_at"] is None


def test_read_cached_catalog_is_offline(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert read_cached_catalog() is None  # no cache file at all
    cache = provider_catalog.catalog_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({"fetched_at": time.time(), "catalog": FAKE_DOC}),
        encoding="utf-8",
    )

    def no_transport(url: str, etag: str | None) -> CatalogDownload:
        raise AssertionError("read_cached_catalog must never touch the network")

    monkeypatch.setattr(provider_catalog, "_http_fetch", no_transport)
    catalog = read_cached_catalog()
    assert catalog is not None
    assert [item.id for item in catalog.providers()] == FAKE_PROVIDER_IDS
    cache.write_text("{broken", encoding="utf-8")
    assert read_cached_catalog() is None


def test_http_fetch_conditions_on_the_etag_and_handles_304(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2

    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(200, headers={"ETag": '"v1"'}, json=FAKE_DOC)
        return httpx2.Response(304)

    real_client = httpx2.Client

    def patched_client(**kwargs: Any) -> httpx2.Client:
        return real_client(transport=httpx2.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx2, "Client", patched_client)
    url = provider_catalog.DEFAULT_CATALOG_URL
    first = provider_catalog._http_fetch(url)
    assert first == CatalogDownload(FAKE_DOC, '"v1"')
    second = provider_catalog._http_fetch(url, '"v1"')
    assert second == CatalogDownload(None, '"v1"')
    assert "if-none-match" not in dict(seen[0].headers)
    assert seen[1].headers.get("if-none-match") == '"v1"'


# ---- fault tolerance & degradation (Acceptance #4) ------------------------------


def test_fault_tolerant_catalog_skips_broken_providers_and_degrades_models() -> None:
    """Acceptance #4: missing fields, bad types and unknown structures degrade safely."""
    import io
    import logging

    from snow_agent.core.agent_models import ModelEntry, thinking_choices

    logger = logging.getLogger("snow_agent")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        corrupted_doc: dict[str, Any] = {
            # Broken provider records (must be skipped, never crash)
            "bad/slug": {"name": "Bad Slug", "api": "https://api.example.com/v1"},
            "non-mapping-provider": ["not", "a", "dict"],
            "bad-url-provider": {"name": "Bad URL", "api": "not-a-valid-url"},
            "http-remote-provider": {"name": "Plain HTTP", "api": "http://api.example.com/v1"},
            "malformed-ipv6-provider": {"name": "Bad IPv6", "api": "https://[::1"},
            # Provider with degraded optional fields + mixed valid/corrupted models
            "zhipu": {
                "name": {"nested": "not a string"},  # degrades to 'zhipu'
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": [123, None, "ZHIPUAI_API_KEY"],
                "doc": 99999,  # degrades to None
                "models": {
                    # 1. Non-mapping model record -> degrades to metadata-free, still selectable
                    "glm-corrupted-record": "not-a-dict",
                    # 2. String reasoning="false" (truthy in Python!) -> degrades to False
                    "glm-bad-reasoning-type": {
                        "name": ["bad-name-type"],
                        "reasoning": "false",
                        "reasoning_options": [{"type": "toggle"}],
                        "tool_call": "yes",
                        "limit": {"context": True},  # bool is subclass of int!
                        "status": 404,
                    },
                    # 3. Corrupted reasoning_options -> degrades to reasoning=False, options=()
                    "glm-bad-options": {
                        "name": "GLM Bad Options",
                        "reasoning": True,
                        "reasoning_options": [
                            "not-a-dict",
                            {"type": "unknown_future_mode", "payload": 1},
                            {"type": "effort", "values": 12345},
                            {"type": "effort", "values": [None, "", "bad\nval"]},
                            {"type": "budget_tokens", "min": True},
                            {"type": "budget_tokens", "min": -500},
                        ],
                    },
                    # 4. Partially corrupted reasoning_options -> valid option survives
                    "glm-partial-options": {
                        "name": "GLM Partial",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "unknown_kind"},
                            {"type": "effort", "values": [123, "low", "high"]},
                        ],
                    },
                    # 5. Model with control character in id -> skipped
                    "bad\nid": {"name": "Bad ID"},
                },
            },
            # Provider where 'models' was changed to a list structure
            "deepseek": {
                "name": "DeepSeek",
                "api": "https://api.deepseek.com",
                "models": [
                    {"id": "deepseek-chat", "reasoning": False},
                    "deepseek-raw-string-entry",
                    12345,
                ],
            },
            # Provider where 'models' is an int
            "alibaba": {
                "name": "Alibaba",
                "api": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "models": 42,
            },
        }

        catalog = ProviderCatalog(corrupted_doc)
        providers = catalog.providers()
        assert [p.id for p in providers] == ["alibaba", "deepseek", "zhipu"]

        zhipu_p = catalog.provider("zhipu")
        assert zhipu_p is not None
        assert zhipu_p.name == "zhipu"  # degraded from dict
        assert zhipu_p.env_var == "ZHIPUAI_API_KEY"
        assert zhipu_p.doc_url is None
        assert catalog.provider("bad-url-provider") is None
        assert catalog.provider("non-mapping-provider") is None

        zhipu_models = {m.id: m for m in catalog.models_for("zhipu")}
        assert set(zhipu_models) == {
            "glm-corrupted-record",
            "glm-bad-reasoning-type",
            "glm-bad-options",
            "glm-partial-options",
        }
        # Degraded models remain selectable with reasoning=False and empty options;
        # absent or corrupted tool_call data degrades to unknown (None), never False
        for degraded_id in (
            "glm-corrupted-record",
            "glm-bad-reasoning-type",
            "glm-bad-options",
        ):
            m = zhipu_models[degraded_id]
            assert m.reasoning is False
            assert m.reasoning_options == ()
            assert m.context_length is None
            assert m.tool_call is None

        partial = zhipu_models["glm-partial-options"]
        assert partial.reasoning is True
        assert partial.reasoning_options == (
            {"type": "effort", "values": ["low", "high"]},
        )

        # Verify thinking_choices works without crashing on every resulting model
        for m in zhipu_models.values():
            entry = ModelEntry(
                id=f"zhipu/{m.id}",
                provider="zhipu",
                protocol="openai",
                base_url="https://open.bigmodel.cn/api/paas/v4",
                model=m.id,
                api_key_path=Path("/cfg/k.env"),
                reasoning=m.reasoning,
                reasoning_options=m.reasoning_options,
            )
            choices = thinking_choices(entry)
            if m.id == "glm-partial-options":
                assert [c.effort for c in choices] == ["low", "high"]
            else:
                assert choices == []

        ds_models = {m.id: m for m in catalog.models_for("deepseek")}
        assert set(ds_models) == {"deepseek-chat", "deepseek-raw-string-entry"}
        assert ds_models["deepseek-raw-string-entry"].reasoning is False

        assert catalog.models_for("alibaba") == []
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)

    logs = stream.getvalue()
    assert "provider_catalog_provider_skipped" in logs
    assert "provider_catalog_provider_degraded" in logs
    assert "provider_catalog_model_degraded" in logs
    assert "provider_catalog_models_invalid" in logs

