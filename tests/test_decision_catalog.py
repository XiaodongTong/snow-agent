"""Decision directory: parsing, endpoint resolution and the cache policy."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest

from _platform_checks import assert_private
from snow_agent.core import decision_catalog as directory
from snow_agent.core.errors import SnowError
from snow_agent.core.provider_catalog import CATALOG_TTL_SECONDS, CatalogDownload


def _systemone(base_url: str, **entry: Any) -> dict[str, Any]:
    """A ``systemone`` endpoint entry, as models.dev states one."""
    return {"systemone": {"base_url": base_url, **entry}}


def _document() -> dict[str, Any]:
    """Providers covering every way a directory record can be kept or dropped."""
    jev = _systemone("https://api.typesafe.ai/v1")
    return {
        "typesafe": {
            "name": "TypeSafe",
            "doc": "https://docs.typesafe.ai/models",
            "env": ["TYPESAFE_API_KEY", "bad-name", 3, "TYPESAFE_API_KEY"],
            "models": {
                "jev-1.13.0": {"type": "decision", "release_date": "2026-09-15", "api": jev},
                "jev-1.14.0": {"type": "decision", "release_date": "2026-10-14", "api": jev},
                "jev-1.0.0": {
                    "type": "decision", "status": "deprecated",
                    "release_date": "2026-06-01", "api": jev,
                },
                "nemotron": {
                    "type": "chat", "api": {"chat-completions": jev["systemone"]},
                },
                "no-api": {"type": "decision"},
                "with space": {"type": "decision", "api": jev},
            },
        },
        "vercel": {
            "models": {
                "openai/gpt-6-luna-decisions": {
                    "type": "decision",
                    "release_date": "2026-10-06",
                    "api": {"decisions": {
                        "base_url": "https://ai-gateway.vercel.sh/v1",
                        "sdk": {"aisdk": "@ai-sdk/openai"},
                    }},
                },
            },
        },
        "deepinfra": {
            "models": {
                "Cloudflare/clef": {
                    "type": "decision", "recommended_api": "systemone",
                    "api": _systemone(
                        "https://api.deepinfra.com/v1/", path="/decisions"
                    ),
                },
                "broken-path": {
                    "type": "decision",
                    "api": _systemone("https://api.deepinfra.com/v1", path="decisions"),
                },
            },
        },
        "butler": {
            "models": {
                "cicero": {
                    "type": "decision", "recommended_api": "systemone",
                    "api": {
                        "decisions": {"base_url": "https://api.butlercompute.com/v1"},
                        "systemone": _systemone(
                            "https://api.butlercompute.com/v1",
                            compatibility={"media_input": "root"},
                        )["systemone"],
                    },
                },
            },
        },
        "google": {
            "models": {
                "gemini-decision-2": {
                    "type": "decision",
                    "api": {"gemini-decisions": {
                        "base_url": "https://generativelanguage.googleapis.com/v1beta",
                    }},
                },
            },
        },
        "azure": {
            "models": {
                "microsoft-decision-1.1": {
                    "type": "decision",
                    "api": _systemone(
                        "https://${AZURE_RESOURCE_NAME}.services.ai.azure.com"
                        "/providers/microsoft/v1"
                    ),
                },
            },
        },
        "insecure": {
            "models": {
                "m": {"type": "decision", "api": _systemone("http://api.example.com/v1")},
            },
        },
        "empty": {"models": {}},
        "not-mapping": "nope",
        "bad id!": {"models": {"m": {"type": "decision", "api": jev}}},
    }


def _age_cache(beyond_ttl: float = 60) -> float:
    """Age the cache past the TTL; returns the written ``fetched_at``."""
    path = directory.decision_catalog_cache_path()
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["fetched_at"] = time.time() - CATALOG_TTL_SECONDS - beyond_ttl
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload["fetched_at"]


def _payload() -> dict[str, Any]:
    return json.loads(directory.decision_catalog_cache_path().read_text(encoding="utf-8"))


def test_directory_keeps_supported_models_with_their_endpoints() -> None:
    catalog = directory.DecisionCatalog(_document())

    # Providers are listed by display name and only when a usable model remains.
    assert [provider.id for provider in catalog.providers()] == [
        "butler", "deepinfra", "typesafe", "vercel",
    ]
    typesafe = catalog.provider("typesafe")
    assert typesafe.name == "TypeSafe" and typesafe.doc == "https://docs.typesafe.ai/models"
    assert typesafe.env == ("TYPESAFE_API_KEY",)  # malformed names and duplicates drop
    assert [model.id for model in typesafe.models] == ["jev-1.14.0", "jev-1.13.0"]  # newest first
    assert typesafe.models[0].release_date == "2026-10-14"
    assert typesafe.models[0].endpoint.url == "https://api.typesafe.ai/v1/systemone"

    # Each model carries the endpoint to call: protocol, trimmed base URL and the host's own path.
    vercel, = catalog.models_for("vercel")
    assert vercel.endpoint.url == "https://ai-gateway.vercel.sh/v1/decisions"
    clef, = catalog.models_for("deepinfra")
    assert clef.endpoint.url == "https://api.deepinfra.com/v1/decisions"
    cicero, = catalog.models_for("butler")
    # ... whichever protocol the directory recommends.
    assert cicero.endpoint.url == "https://api.butlercompute.com/v1/systemone"

    # Another protocol, an env-templated or insecure URL, a bad path, no usable
    # model, a malformed record or a malformed id leaves nothing selectable.
    for dropped in ("google", "azure", "insecure", "empty", "not-mapping", "bad id!", "unknown"):
        assert catalog.provider(dropped) is None and catalog.models_for(dropped) == ()
    assert directory.DecisionCatalog("not a mapping").providers() == []
    assert directory.DecisionCatalog({}).providers() == []


def test_directory_cache_fetches_once_then_serves_offline(snow_config: Path) -> None:
    path = directory.decision_catalog_cache_path()
    calls: list[tuple[str, str | None]] = []
    outcomes: list[Any] = []

    def fetch(url: str, etag: str | None) -> CatalogDownload:
        calls.append((url, etag))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def no_network(url: str, etag: str | None) -> CatalogDownload:
        raise AssertionError("the cache must be served without a request")

    # Without a cache only a usable document helps.
    outcomes[:] = [RuntimeError("down"), CatalogDownload({}, None)]
    for _ in range(2):
        with pytest.raises(SnowError) as failed:
            directory.load_decision_catalog(fetch=fetch)
        assert failed.value.code == "decision_catalog_unavailable"
    assert calls == [(directory.DEFAULT_DECISION_CATALOG_URL, None)] * 2 and not path.exists()

    # A 200 stores the document and its etag, readable by the owner only.
    outcomes[:] = [CatalogDownload(_document(), '"v1"')]
    assert directory.load_decision_catalog(fetch=fetch).provider("typesafe")
    assert_private(path, 0o600)
    assert _payload()["etag"] == '"v1"'
    assert directory.read_cached_decision_catalog().provider("vercel")
    assert directory.load_decision_catalog(fetch=no_network).provider("vercel")

    # A stale cache is refreshed on its etag; a 304 keeps document and etag and renews the age.
    stale = _age_cache()
    outcomes[:] = [CatalogDownload(None, '"v1"')]
    assert directory.load_decision_catalog(fetch=fetch).provider("typesafe")
    assert calls[-1] == (directory.DEFAULT_DECISION_CATALOG_URL, '"v1"')
    assert _payload()["fetched_at"] > stale and _payload()["etag"] == '"v1"'
    directory.load_decision_catalog(fetch=no_network)  # fresh again

    # A failed refresh serves the stale document as-is and is not retried within the window.
    stale = _age_cache()
    outcomes[:] = [RuntimeError("down")]
    assert directory.load_decision_catalog(fetch=fetch).provider("typesafe")
    payload = _payload()
    assert payload["fetched_at"] == stale and payload["refresh_failed_at"] is not None
    assert directory.load_decision_catalog(fetch=no_network).provider("vercel")

    # Past the window a 200 replaces the document and etag and clears the failure.
    payload["refresh_failed_at"] = 0
    path.write_text(json.dumps(payload), encoding="utf-8")
    outcomes[:] = [CatalogDownload({"nvidia": _document()["vercel"]}, '"v2"')]
    refreshed = directory.load_decision_catalog(fetch=fetch)
    assert calls[-1] == (directory.DEFAULT_DECISION_CATALOG_URL, '"v1"')
    assert [provider.id for provider in refreshed.providers()] == ["nvidia"]
    payload = _payload()
    assert payload["etag"] == '"v2"' and payload["refresh_failed_at"] is None


def test_directory_url_override_and_damaged_cache(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://mirror.example.com/decisions.json"
    monkeypatch.setenv(directory.DECISION_CATALOG_URL_ENV, url)
    seen: list[str | None] = []

    def fetch(requested: str, etag: str | None) -> CatalogDownload:
        seen.append(etag)
        assert requested == url
        return CatalogDownload(_document(), None)

    directory.load_decision_catalog(fetch=fetch)
    path = directory.decision_catalog_cache_path()
    for damaged in ("not json", "[]", json.dumps({"fetched_at": "now", "catalog": _document()}),
                    json.dumps({"fetched_at": time.time(), "catalog": {}})):
        path.write_text(damaged, encoding="utf-8")
        assert directory.read_cached_decision_catalog() is None
    # A damaged cache is no fallback: the next load has to download again.
    assert seen == [None] and directory.load_decision_catalog(fetch=fetch).provider("typesafe")


def test_directory_http_fetch_conditions_on_the_etag(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx2.Response(304)
        if request.url.path == "/empty.json":
            return httpx2.Response(200, json={})
        if request.url.path == "/missing.json":
            return httpx2.Response(404, text="no such document")
        return httpx2.Response(200, headers={"ETag": '"v1"'}, json=_document())

    real_client = httpx2.Client

    def patched_client(**kwargs: Any) -> httpx2.Client:
        return real_client(transport=httpx2.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx2, "Client", patched_client)
    url = "https://models.example.com/decisions.json?type=decision"
    download = directory._http_fetch(url)
    assert download.document and download.etag == '"v1"' and seen == [None]
    assert directory._http_fetch(url, '"v1"') == CatalogDownload(None, '"v1"')
    assert seen == [None, '"v1"']  # the stored etag travels as If-None-Match
    for path in ("/empty.json", "/missing.json"):
        with pytest.raises(Exception):
            directory._http_fetch(f"https://models.example.com{path}")
