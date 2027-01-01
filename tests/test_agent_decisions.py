"""Decision providers, settings, wire protocols and key verification."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml

from _platform_checks import assert_private
from snow_agent.core import agent_decisions as decisions
from snow_agent.core.agent_decisions import (
    BUNDLED_PROVIDERS,
    DecisionEndpoint,
    DecisionKey,
    DecisionModel,
    ask_probability,
    decision_path,
    decision_providers,
    discover_decisions,
    load_decision_model,
    save_decision_model,
    verify_decision,
)
from snow_agent.core.agent_models_document import ModelEntry
from snow_agent.core.decision_catalog import DecisionCatalog, decision_catalog_cache_path
from snow_agent.core.errors import SnowError
from snow_agent.core.provider_catalog import catalog_cache_path
from snow_agent.core.provider_models import EndpointModel


def _document() -> dict[str, Any]:
    return {
        "openrouter": {
            "name": "OpenRouter", "env": ["OPENROUTER_API_KEY"],
            "models": {
                "typesafe/jev-1.16": {
                    "type": "decision", "release_date": "2026-12-16",
                    "api": {"systemone": {"base_url": "https://openrouter.ai/api/v1"}},
                },
                "typesafe/jev-1.14": {
                    "type": "decision", "release_date": "2026-10-14",
                    "api": {"systemone": {"base_url": "https://openrouter.ai/api/v1"}},
                },
            },
        },
        "typesafe": {
            "name": "TypeSafe", "env": ["TYPESAFE_API_KEY"],
            "models": {
                "jev-1.16.0": {
                    "type": "decision",
                    "api": {"systemone": {"base_url": "https://api.typesafe.ai/v1"}},
                },
            },
        },
        "vercel": {
            "env": ["AI_GATEWAY_API_KEY"],
            "models": {
                "typesafe-ai/jev": {
                    "type": "decision",
                    "api": {"decisions": {"base_url": "https://ai-gateway.vercel.sh/v1"}},
                },
            },
        },
    }


def _entry(entry_id: str, base_url: str, key: str) -> ModelEntry:
    return ModelEntry(
        id=entry_id, provider="custom", protocol="openai", base_url=base_url,
        model=entry_id, api_key_path=Path("/unused"), api_key=key,
    )


def _transport(monkeypatch: pytest.MonkeyPatch, replies: list[Any]) -> list[httpx2.Request]:
    """Script the decision endpoint's answers (status, body) and record requests."""
    calls: list[httpx2.Request] = []

    async def send(
        client: httpx2.AsyncClient, request: httpx2.Request, **kwargs: Any
    ) -> httpx2.Response:
        calls.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, content, *headers = reply
        return httpx2.Response(status, content=content, request=request, headers=headers[0] if headers else {})

    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    return calls


def test_bundled_providers_merge_with_the_directory_and_lend_chat_keys(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the bundled providers exist until a directory does; their records are shared.
    assert list(decision_providers(DecisionCatalog({}))) == ["opencode-go", "opencode"]
    assert decision_providers(DecisionCatalog({}))["opencode"] is BUNDLED_PROVIDERS["opencode"]

    # The chat catalog cache documents which base URL a provider's chat entries use.
    catalog_cache_path().parent.mkdir(parents=True, exist_ok=True)
    catalog_cache_path().write_text(json.dumps({
        "fetched_at": time.time(), "etag": None, "refresh_failed_at": None,
        "catalog": {"openrouter": {
            "name": "OpenRouter", "npm": "@openrouter/ai-sdk-provider",
            "api": "https://openrouter.ai/api/v1/", "models": {},
        }},
    }), encoding="utf-8")
    # Resolving by id reads both caches, as a running chat does.
    decision_catalog_cache_path().write_text(json.dumps({
        "fetched_at": time.time(), "etag": None, "refresh_failed_at": None, "catalog": _document(),
    }), encoding="utf-8")
    providers = decision_providers(DecisionCatalog(_document()))
    assert list(providers) == ["opencode-go", "opencode", "openrouter", "typesafe", "vercel"]
    assert providers["openrouter"].chat_url == "https://openrouter.ai/api/v1/"
    assert providers["typesafe"].chat_url is None
    assert providers["vercel"].env == ("AI_GATEWAY_API_KEY",)
    assert providers["openrouter"].endpoint is None and providers["opencode-go"].listing_url

    # A chat entry on the provider's host lends its key; another host or provider does not.
    lent = _entry("custom/or-chat", "https://openrouter.ai/api/v1", "lent-key")
    assert providers["openrouter"].accepts(lent) and not providers["typesafe"].accepts(lent)
    key = DecisionKey(key_from="custom/or-chat")
    assert key.resolve("openrouter", (lent,)) == "lent-key"
    assert key.resolve(providers["openrouter"], (lent,)) == "lent-key"
    elsewhere = _entry("custom/or-chat", "https://elsewhere.example/v1", "k")
    refused = (("typesafe", (lent,)), ("openrouter", (elsewhere,)), ("openrouter", ()))
    for provider, entries in refused:
        with pytest.raises(SnowError) as failed:
            key.resolve(provider, entries)
        assert failed.value.code == "decision_key_unavailable"
    with pytest.raises(SnowError) as failed:
        DecisionKey(key_from="custom/gone").resolve("openrouter", (lent,))
    assert failed.value.code == "decision_key_unavailable"
    assert DecisionKey(api_key="own").resolve("nobody", ()) == "own"

    # A caller holding the record asks without any cache lookup; a private key never looks one up.
    def no_lookup(*args: Any, **kwargs: Any) -> None:
        pytest.fail("the provider record was at hand")

    monkeypatch.setattr(decisions, "decision_provider", no_lookup)
    answered = (200, b'{"answers":{"enter":{"type":"noul","noul":1}}}')
    checked = (200, b'{"answers":{"check":{"type":"noul","noul":1}}}')
    calls = _transport(monkeypatch, [answered, checked])
    endpoint = DecisionEndpoint("systemone", "https://openrouter.ai/api/v1")
    choice = DecisionModel("openrouter", "typesafe/jev-1.16", key, endpoint)
    probability = asyncio.run(ask_probability(
        choice, (lent,), provider=providers["openrouter"],
        state="s", question="enter", instructions="i",
    ))
    assert probability == 1.0 and calls[0].headers["authorization"] == "Bearer lent-key"
    own = DecisionModel("openrouter", "typesafe/jev-1.16", DecisionKey("own"), endpoint)
    asyncio.run(verify_decision(own, (lent,)))
    assert calls[1].headers["authorization"] == "Bearer own"


def test_settings_save_the_endpoint_and_old_files_still_load(snow_config: Path) -> None:
    snow_config.mkdir(parents=True, exist_ok=True)

    # A file saved before endpoints were stored names a bundled provider.
    (snow_config / "decision_model.yaml").write_text(yaml.safe_dump({
        "protocol": "systemone", "provider": "opencode-go", "model": "jev-1.16",
        "api_key": "old-key",
    }), encoding="utf-8")
    loaded = load_decision_model()
    assert loaded == DecisionModel("opencode-go", "jev-1.16", DecisionKey("old-key"))
    go_url = "https://opencode.ai/inference/go/systemone/v1/systemone"
    assert loaded.resolve_endpoint().url == go_url

    # The endpoint travels with the choice: protocol, base URL and the host's own path.
    save_decision_model(DecisionModel(
        "vercel", "typesafe-ai/jev", DecisionKey("private-key"),
        DecisionEndpoint("decisions", "https://ai-gateway.vercel.sh/v1/"),
    ))
    saved = yaml.safe_load(decision_path().read_text(encoding="utf-8"))["decision_model"]
    assert saved == {
        "protocol": "decisions", "provider": "vercel", "model": "typesafe-ai/jev",
        "base_url": "https://ai-gateway.vercel.sh/v1", "api_key": "private-key",
    }
    assert_private(decision_path(), 0o600)
    reloaded = load_decision_model()
    assert reloaded == DecisionModel("vercel", "typesafe-ai/jev", DecisionKey("private-key"))
    assert reloaded.resolve_endpoint().url == "https://ai-gateway.vercel.sh/v1/decisions"
    save_decision_model(DecisionModel(
        "deepinfra", "Cloudflare/clef", DecisionKey(key_from="custom/or-chat"),
        DecisionEndpoint("systemone", "https://api.deepinfra.com/v1", "/decisions"),
    ))
    saved = yaml.safe_load(decision_path().read_text(encoding="utf-8"))["decision_model"]
    assert saved["path"] == "/decisions" and saved["key_from"] == "custom/or-chat"
    assert "api_key" not in saved
    assert load_decision_model().resolve_endpoint().url == "https://api.deepinfra.com/v1/decisions"

    # Nothing usable comes from a broken file.
    base = {
        "protocol": "systemone", "provider": "openrouter", "model": "typesafe/jev-1.16",
        "api_key": "k",
    }
    broken = [
        "bad: [",
        {**base, "protocol": "gemini-decisions"},
        base,  # not a bundled provider and no endpoint
        {**base, "base_url": "https://${ACCOUNT}.example.com/v1"},
        {**base, "base_url": "http://api.example.com/v1"},
        {**base, "base_url": "https://openrouter.ai/api/v1", "path": "systemone"},
        {**base, "base_url": "https://openrouter.ai/api/v1", "key_from": "custom/or-chat"},
    ]
    for document in broken:
        text = document if isinstance(document, str) else yaml.safe_dump({"decision_model": document})
        decision_path().write_text(text, encoding="utf-8")
        with pytest.raises(SnowError) as failed:
            load_decision_model()
        assert failed.value.code == "decision_config_invalid"

    # A choice that resolves to no endpoint cannot be saved or asked.
    orphan = DecisionModel("nobody", "m", DecisionKey("k"))
    for outcome in (lambda: save_decision_model(orphan),
                    lambda: asyncio.run(verify_decision(orphan, ()))):
        with pytest.raises(SnowError) as failed:
            outcome()
        assert failed.value.code == "decision_endpoint_unavailable"


def test_decisions_protocol_sends_a_predicate_and_reads_its_probability(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    choice = DecisionModel(
        "vercel", "typesafe-ai/jev", DecisionKey("private-key"),
        DecisionEndpoint("decisions", "https://ai-gateway.vercel.sh/v1"),
    )
    good = (
        b'{"model":"typesafe-ai/jev","answers":[{"type":"predicate","name":"enter",'
        b'"probability":0.91}],"usage":{"input_tokens":40}}'
    )
    calls = _transport(monkeypatch, [
        (200, good),
        (200, b'{"answers":[{"type":"refusal","name":"enter"}]}'),
        (200, b'{"answers":[{"type":"predicate","name":"other","probability":0.9}]}'),
        (200, b'{"answers":[{"type":"predicate","name":"enter","probability":0.9},'
              b'{"type":"predicate","name":"enter","probability":0.1}]}'),
        (200, b'{"answers":[{"type":"predicate","name":"enter","probability":true}]}'),
        (200, b'{"answers":[{"type":"predicate","name":"enter","probability":"0.9"}]}'),
        (200, b'{"answers":[{"type":"predicate","name":"enter","probability":1.2}]}'),
        (200, b'{"answers":{"enter":{"probability":0.9}}}'),
        (200, b'{"answers":[{"type":"predicate","name":"enter",'
              b'"probability":0.9,"probability":0.1}]}'),
        (200, b'{"error":{"message":"no model"},"answers":[]}'),
        (200, b'not json'),
        (401, b'{"error":"bad key"}'), (429, b"slow down"), (404, b"no such model"),
        httpx2.ConnectError("refused"),
    ])
    ask = lambda: asyncio.run(ask_probability(  # noqa: E731
        choice, (), state="exchange", question="enter", instructions="Should it enter?",
    ))
    assert ask() == 0.91
    request, = calls
    assert request.method == "POST"
    assert str(request.url) == "https://ai-gateway.vercel.sh/v1/decisions"
    assert request.headers["authorization"] == "Bearer private-key"
    assert "x-opencode-session" not in request.headers
    assert json.loads(request.content) == {
        "model": "typesafe-ai/jev", "input": "exchange",
        "questions": [{"type": "predicate", "name": "enter", "instructions": "Should it enter?"}],
    }
    codes = []
    for _ in range(10):
        with pytest.raises(SnowError) as failed:
            ask()
        codes.append(failed.value.code)
    assert codes == ["decision_answer_invalid"] * 10
    expected_codes = (
        "model_auth_failed", "model_rate_limited", "model_request_failed", "model_request_failed",
    )
    for expected in expected_codes:
        with pytest.raises(SnowError) as failed:
            ask()
        assert failed.value.code == expected
        assert "private-key" not in str(failed.value) and "refused" not in str(failed.value)


def test_decision_check_reports_minimax_token_plan_exhaustion(monkeypatch):
    endpoint = DecisionEndpoint("systemone", "https://api.minimax.cn/anthropic/v1")
    choice = DecisionModel("minimax", "test-model", DecisionKey("k"), endpoint)
    error = {"type": "rate_limit_error", "message": "已达到 Token Plan 用量上限 (2056)"}
    body = json.dumps({"error": error}).encode()
    calls = _transport(monkeypatch, [(429, body), (429, body, {"Retry-After": "15"})])
    with pytest.raises(SnowError) as failed:
        asyncio.run(verify_decision(choice, ()))
    assert failed.value.code == "model_quota_exhausted"
    assert len(calls) == 1
    with pytest.raises(SnowError) as limited:
        asyncio.run(verify_decision(choice, ()))
    assert limited.value.code == "model_rate_limited" and len(calls) == 2


def test_directory_models_are_verified_until_one_answers(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = DecisionCatalog(_document())
    provider = decision_providers(catalog)["openrouter"]
    key = DecisionKey("k")

    # A model closed to the key only moves on; the answering one is reported.
    calls = _transport(monkeypatch, [
        (404, b"no such model"),
        (200, b'{"answers":{"check":{"type":"noul","noul":0.5}}}'),
    ])
    found = asyncio.run(discover_decisions(provider, key, (), catalog=catalog))
    assert isinstance(found, decisions.DecisionChoices)
    assert [choice.model for choice in found.models] == ["typesafe/jev-1.16", "typesafe/jev-1.14"]
    assert found.verified == 1 and found.models[1].id == "openrouter/typesafe/jev-1.14"
    assert [str(request.url) for request in calls] == ["https://openrouter.ai/api/v1/systemone"] * 2
    assert json.loads(calls[1].content)["model"] == "typesafe/jev-1.14"
    assert json.loads(calls[1].content)["questions"]["check"]["type"] == "noul"
    assert calls[1].headers["authorization"] == "Bearer k"

    # Verification is bounded: five unusable models end in one clear failure.
    wide = DecisionCatalog({"wide": {
        "models": {f"m{i}": {"type": "decision", "release_date": f"2026-01-0{i + 1}",
                             "api": {"systemone": {"base_url": "https://wide.example/v1"}}}
                   for i in range(6)},
    }})
    calls = _transport(monkeypatch, [(200, b"garbage")] * 6)
    with pytest.raises(SnowError) as failed:
        asyncio.run(discover_decisions(decision_providers(wide)["wide"], key, (), catalog=wide))
    assert failed.value.code == "decision_models_unavailable"
    assert [str(request.url) for request in calls] == ["https://wide.example/v1/systemone"] * 5

    # Rejected credentials, a rate limit and an unreachable host surface at once.
    for reply, code in (((401, b"no"), "model_auth_failed"), ((429, b"slow"), "model_rate_limited"),
                        (httpx2.ConnectError("refused"), "model_request_failed")):
        _transport(monkeypatch, [reply])
        with pytest.raises(SnowError) as failed:
            asyncio.run(discover_decisions(provider, key, (), catalog=catalog))
        assert failed.value.code == code
    with pytest.raises(SnowError) as failed:
        asyncio.run(discover_decisions("nobody", key, (), catalog=catalog))
    assert failed.value.code == "decision_provider_unknown"


def test_listing_provider_models_come_from_its_own_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def listing(**kwargs: Any) -> list[EndpointModel]:
        return [
            EndpointModel("gpt-6-luna", None, "chat"),
            EndpointModel("jev-1.14", None, "decision", ("systemone",)),
            EndpointModel("jev-1.16", None, "decision", ("systemone",)),
            EndpointModel("retired", "2025-01-01", "decision"),
            EndpointModel("other-protocol", None, "decision", ("decisions",)),
        ]

    monkeypatch.setattr(decisions, "list_endpoint_models", listing)
    calls = _transport(monkeypatch, [])
    found = asyncio.run(discover_decisions("opencode-go", DecisionKey("k"), ()))
    assert [choice.model for choice in found.models] == ["jev-1.14", "jev-1.16"]
    assert found.verified is None and not calls
    go_url = "https://opencode.ai/inference/go/systemone/v1/systemone"
    assert found.models[0].resolve_endpoint().url == go_url
