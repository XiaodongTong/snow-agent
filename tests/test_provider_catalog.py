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

