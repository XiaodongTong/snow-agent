"""Offline tests for live provider model discovery.

The openai SDK client and the anthropic SDK client seams are replaced
with fakes, so no network access happens. Async entry points run through
``asyncio.run`` (plain pytest, no asyncio plugin).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from snow_agent.core import provider_models
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import _anthropic_base_url
from snow_agent.core.provider_catalog import CatalogModel, ProviderCatalog
from snow_agent.core.provider_models import DiscoveredModel, discover_models


class FakeStatusError(Exception):
    """SDK-style error carrying only a status code."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status


class FakeSdkModels:
    def __init__(self, result: Any) -> None:
        self._result = result

    async def list(self) -> Any:
        if isinstance(self._result, BaseException):
            raise self._result

        def page_item(item: Any) -> Any:
            if isinstance(item, dict):
                return SimpleNamespace(**item)
            return SimpleNamespace(id=item)

        return SimpleNamespace(data=[page_item(item) for item in self._result])


class FakeSdkClient:
    def __init__(self, result: Any) -> None:
        self.models = FakeSdkModels(result)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _install_openai_listing(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> FakeSdkClient:
    client = FakeSdkClient(result)

    def factory(base_url: str, api_key: str) -> FakeSdkClient:
        return client

    monkeypatch.setattr(provider_models, "_openai_listing_client", factory)
    return client


def _install_anthropic_listing(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> None:
    from anthropic import AsyncAnthropic

    transport = httpx2.MockTransport(handler)

    def factory(base_url: str, api_key: str) -> Any:
        http = httpx2.AsyncClient(transport=transport)
        return AsyncAnthropic(
            base_url=_anthropic_base_url(base_url),
            api_key=api_key,
            http_client=http,
            max_retries=0,
        )

    monkeypatch.setattr(provider_models, "_anthropic_listing_client", factory)


def _catalog_models() -> list[CatalogModel]:
    return [
        CatalogModel(
            id="glm-4.7",
            name="GLM-4.7",
            reasoning=True,
            reasoning_options=({"type": "effort", "values": ["low", "high"]},),
            tool_call=True,
            context_length=131072,
            deprecated=False,
        ),
        CatalogModel(
            id="glm-3-old",
            name="GLM 3 (old)",
            reasoning=False,
            reasoning_options=(),
            tool_call=False,
            context_length=8192,
            deprecated=True,
        ),
    ]


# ---- endpoint listing ---------------------------------------------------------


def test_openai_listing_returns_endpoint_records_as_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _install_openai_listing(monkeypatch, ["glm-4.7", "glm-4.6", "glm-4.7"])
    records = asyncio.run(
        provider_models.list_endpoint_models(
            protocol="openai", base_url="https://api.example.com/v1", api_key="key-1"
        )
    )
    # The endpoint order is kept verbatim; dedupe and sorting happen in
    # discover_models.
    assert [(record.id, record.retire_date) for record in records] == [
        ("glm-4.7", None),
        ("glm-4.6", None),
        ("glm-4.7", None),
    ]
    assert client.closed


def test_openai_listing_reads_shutdown_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(
        monkeypatch,
        [
            {"id": "gpt-o3", "shutdown_date": "2026-12-11"},
            {"id": "gpt-new", "shutdown_date": "2027-04-01T00:00:00Z"},
            {"id": "gpt-mystery", "shutdown_date": "not-a-date"},
            {"id": "gpt-plain"},
        ],
    )
    records = asyncio.run(
        provider_models.list_endpoint_models(
            protocol="openai", base_url="https://api.example.com/v1", api_key="key-1"
        )
    )
    by_id = {record.id: record.retire_date for record in records}
    assert by_id == {
        "gpt-o3": "2026-12-11",
        "gpt-new": "2027-04-01",
        "gpt-mystery": None,
        "gpt-plain": None,
    }


def test_openai_listing_maps_status_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_openai_listing(monkeypatch, FakeStatusError(401))
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            provider_models.list_endpoint_models(
                protocol="openai", base_url="https://api.example.com/v1", api_key="bad"
            )
        )
    assert exc.value.code == "model_auth_failed"
    assert "bad" not in exc.value.message


def test_openai_listing_maps_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_openai_listing(monkeypatch, RuntimeError("boom"))
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            provider_models.list_endpoint_models(
                protocol="openai", base_url="https://api.example.com/v1", api_key="k"
            )
        )
    assert exc.value.code == "model_request_failed"
    assert "boom" not in exc.value.message


def test_anthropic_listing_parses_models_route(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx2.Response(200, json={"data": [{"id": "MiniMax-M3.1-flash"}]})

    _install_anthropic_listing(monkeypatch, handler)
    records = asyncio.run(
        provider_models.list_endpoint_models(
            protocol="anthropic", base_url="https://api.minimaxi.com/anthropic", api_key="k1"
        )
    )
    assert [record.id for record in records] == ["MiniMax-M3.1-flash"]
    assert seen["url"] == "https://api.minimaxi.com/anthropic/v1/models"
    assert seen["auth"] == "Bearer k1"


def test_anthropic_listing_strips_trailing_v1_and_applies_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        seen["version"] = request.headers.get("anthropic-version")
        return httpx2.Response(200, json={"data": [{"id": "MiniMax-M3.1-flash"}]})

    _install_anthropic_listing(monkeypatch, handler)
    records = asyncio.run(
        provider_models.list_endpoint_models(
            protocol="anthropic",
            base_url="https://api.minimax.io/anthropic/v1",
            api_key="k1",
            headers={"x-api-key": "{api_key}", "anthropic-version": "2023-06-01"},
        )
    )
    assert [record.id for record in records] == ["MiniMax-M3.1-flash"]
    assert seen["url"] == "https://api.minimax.io/anthropic/v1/models"
    assert seen["key"] == "k1"
    assert seen["version"] == "2023-06-01"


def test_anthropic_listing_maps_auth_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"error": {"type": "authentication_error"}})

    _install_anthropic_listing(monkeypatch, handler)
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            provider_models.list_endpoint_models(
                protocol="anthropic", base_url="https://api.example.com", api_key="nope"
            )
        )
    assert exc.value.code == "model_auth_failed"


# ---- discovery merge -------------------------------------------------------------


def test_discovery_enriches_endpoint_ids_with_catalog_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["glm-4.7", "unknown-model"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_catalog_models(),
        )
    )
    by_id = {model.id: model for model in models}
    assert by_id["glm-4.7"].source == "endpoint"
    assert by_id["glm-4.7"].name == "GLM-4.7"
    assert by_id["glm-4.7"].reasoning is True
    assert by_id["glm-4.7"].reasoning_options == (
        {"type": "effort", "values": ["low", "high"]},
    )
    assert by_id["unknown-model"].reasoning is False
    assert by_id["unknown-model"].reasoning_options == ()


def test_discovery_falls_back_to_catalog_without_deprecated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, FakeStatusError(404))
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_catalog_models(),
        )
    )
    assert [model.id for model in models] == ["glm-4.7"]
    assert all(model.source == "catalog" for model in models)


def test_discovery_without_catalog_raises_endpoint_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, FakeStatusError(401))
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            discover_models(
                protocol="openai",
                base_url="https://api.example.com/v1",
                api_key="bad",
            )
        )
    assert exc.value.code == "model_auth_failed"


def test_discovery_endpoint_empty_without_catalog_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, [])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
        )
    )
    # An empty but successful listing surfaces as an empty result; the setup
    # wizard turns that into its retryable model_list_empty message.
    assert models == []


def test_discovered_model_is_a_plain_value() -> None:
    model = DiscoveredModel(
        id="m", name=None, reasoning=False, reasoning_options=(), source="endpoint"
    )
    assert model.id == "m"


def test_anthropic_listing_maps_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError("boom")

    _install_anthropic_listing(monkeypatch, handler)
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            provider_models.list_endpoint_models(
                protocol="anthropic", base_url="https://api.example.com", api_key="k"
            )
        )
    assert exc.value.code == "model_request_failed"
    assert "boom" not in exc.value.message


def test_anthropic_listing_maps_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"<html>not json</html>")

    _install_anthropic_listing(monkeypatch, handler)
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            provider_models.list_endpoint_models(
                protocol="anthropic", base_url="https://api.example.com", api_key="k"
            )
        )
    assert exc.value.code == "model_request_failed"


def test_discovery_auth_failure_never_falls_back_to_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, FakeStatusError(401))
    with pytest.raises(SnowError) as exc:
        asyncio.run(
            discover_models(
                protocol="openai",
                base_url="https://api.example.com/v1",
                api_key="wrong",
                catalog_models=_catalog_models(),
            )
        )
    assert exc.value.code == "model_auth_failed"


def test_discovery_network_failure_falls_back_to_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, RuntimeError("connect refused"))
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_catalog_models(),
        )
    )
    assert [model.id for model in models] == ["glm-4.7"]
    assert all(model.source == "catalog" for model in models)


# ---- curation ---------------------------------------------------------------------


def _glm_catalog_models() -> list[CatalogModel]:
    """A zhipu-shaped catalog slice: one flagship and one flash line."""

    def model(
        model_id: str,
        *,
        family: str | None = None,
        release_date: str | None = None,
        deprecated: bool = False,
        tool_call: bool = True,
        text_chat: bool | None = True,
    ) -> CatalogModel:
        return CatalogModel(
            id=model_id,
            name=model_id,
            reasoning=True,
            reasoning_options=(),
            tool_call=tool_call,
            context_length=131072,
            deprecated=deprecated,
            family=family,
            release_date=release_date,
            text_chat=text_chat,
        )

    return [
        model("glm-4.5", family="glm", release_date="2025-07-28"),
        model("glm-4.5-air", family="glm-air", release_date="2025-07-28"),
        model("glm-5.2", family="glm", release_date="2026-06-13"),
        model("glm-5.3", family="glm", release_date="2026-08-14"),
        model("glm-5.3-flash", family="glm-flash", release_date="2026-08-26"),
        model("glm-chat-mark", tool_call=False, text_chat=False),
        model("glm-retired-mark", family="glm", release_date="2026-01-01", deprecated=True),
        model("glm-nodate", family="glm"),
    ]


def test_endpoint_discovery_folds_legacy_generations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(
        monkeypatch,
        [
            "glm-4.5",
            "glm-4.5-air",
            "glm-5.2",
            "glm-5.3",
            "glm-5.3-flash",
            "glm-chat-mark",
            "glm-retired-mark",
            "glm-nodate",
            "glm-unknown-to-catalog",
        ],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_glm_catalog_models(),
        )
    )
    # The glm family folds to its newest served release; catalog-deprecated
    # and non-chat models drop; the catalog covers this endpoint, so the
    # uncatalogued id drops too; family members without a release date stay,
    # newest release first, unknown dates last.
    assert [model.id for model in models] == [
        "glm-5.3-flash",
        "glm-5.3",
        "glm-4.5-air",
        "glm-nodate",
    ]
    assert all(model.source == "endpoint" for model in models)
    assert models[0].release_date == "2026-08-26"
    assert models[1].name == "glm-5.3"


def test_endpoint_discovery_drops_shutdown_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(
        monkeypatch,
        [
            {"id": "m-dead", "shutdown_date": "2020-01-01"},
            {"id": "m-dying-today", "shutdown_date": date.today().isoformat()},
            {"id": "m-dying-later", "shutdown_date": "2099-06-01"},
            {"id": "m-unparseable", "shutdown_date": "not-a-date"},
            {"id": "m-alive"},
        ],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
        )
    )
    # A published shutdown date is the deprecation notice, arrived or not;
    # an unparseable one is no notice.
    assert [model.id for model in models] == ["m-alive", "m-unparseable"]


def test_endpoint_discovery_orders_newest_first_with_id_ties(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["m-old", "m-alias", "m-snapshot", "m-nodate"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=[
                CatalogModel(
                    id="m-old",
                    name=None,
                    reasoning=False,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                    family="f",
                    release_date="2025-01-01",
                ),
                CatalogModel(
                    id="m-alias",
                    name=None,
                    reasoning=False,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                    family="f",
                    release_date="2026-05-05",
                ),
                CatalogModel(
                    id="m-snapshot",
                    name=None,
                    reasoning=False,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                    family="f",
                    release_date="2026-05-05",
                ),
                CatalogModel(
                    id="m-nodate",
                    name=None,
                    reasoning=False,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                ),
            ],
        )
    )
    # Equal release dates (alias + dated snapshot) both stay in id order;
    # the superseded generation drops; catalog models without dates sort last.
    assert [model.id for model in models] == ["m-alias", "m-snapshot", "m-nodate"]


def test_catalog_fallback_curates_generations_and_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, FakeStatusError(404))
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_glm_catalog_models(),
        )
    )
    assert [model.id for model in models] == [
        "glm-5.3-flash",
        "glm-5.3",
        "glm-4.5-air",
        "glm-nodate",
    ]
    assert all(model.source == "catalog" for model in models)


# ---- dated snapshots and non-chat ids -------------------------------------------


def _openai_slice_catalog() -> list[CatalogModel]:
    """A catalog slice shaped like the real OpenAI families."""

    def model(
        model_id: str,
        *,
        name: str | None = None,
        reasoning: bool = True,
        family: str | None = None,
        release_date: str | None = None,
        deprecated: bool = False,
    ) -> CatalogModel:
        return CatalogModel(
            id=model_id,
            name=name or model_id,
            reasoning=reasoning,
            reasoning_options=(),
            tool_call=True,
            context_length=None,
            deprecated=deprecated,
            family=family,
            release_date=release_date,
        )

    return [
        model(
            "gpt-6.1-terra",
            name="GPT-6.1 Terra",
            family="gpt-terra",
            release_date="2026-10-26",
        ),
        model(
            "gpt-6.1-terra-healthcare",
            name="GPT-6.1 Terra Healthcare",
            family="gpt-terra",
            release_date="2026-11-02",
        ),
        model("gpt-5.5", name="GPT-5.5", family="gpt", release_date="2026-04-23"),
        model("gpt-5.5-pro", name="GPT-5.5 Pro", family="gpt-pro", release_date="2026-04-23"),
        model("gpt-5.4", name="GPT-5.4", family="gpt", release_date="2026-03-05"),
        model(
            "gpt-5.4-nano",
            name="GPT-5.4 nano",
            family="gpt-nano",
            release_date="2026-03-17",
        ),
        model(
            "gpt-4.1",
            name="GPT-4.1",
            reasoning=False,
            family="gpt-4.1",
            release_date="2025-04-14",
        ),
        model(
            "gpt-4.1-security",
            family="gpt-4.1-security",
            release_date="2025-06-01",
            deprecated=True,
        ),
    ]


def test_snapshot_drops_when_alias_is_also_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["gpt-4.1", "gpt-4.1-2025-04-14"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_openai_slice_catalog(),
        )
    )
    # The undated alias represents the generation; its dated snapshot drops.
    assert [model.id for model in models] == ["gpt-4.1"]


def test_snapshot_without_alias_inherits_base_catalog_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["gpt-5.4-2026-03-05"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_openai_slice_catalog(),
        )
    )
    # The alias is absent, so the snapshot stays and carries the alias's
    # catalog metadata (name, reasoning, release date).
    assert [model.id for model in models] == ["gpt-5.4-2026-03-05"]
    assert models[0].name == "GPT-5.4"
    assert models[0].reasoning is True
    assert models[0].release_date == "2026-03-05"


def test_inherited_snapshot_metadata_feeds_family_folding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["gpt-5.4-2026-03-05", "gpt-5.5"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_openai_slice_catalog(),
        )
    )
    # The snapshot inherits the gpt family, so the newer gpt-5.5 folds it.
    assert [model.id for model in models] == ["gpt-5.5"]


def test_snapshot_uses_its_own_catalog_record_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        CatalogModel(
            id="gpt-5.4-2026-03-05",
            name="GPT-5.4 Snapshot",
            reasoning=False,
            reasoning_options=(),
            tool_call=True,
            context_length=None,
            deprecated=False,
            family="gpt-snapshot",
            release_date="2026-01-05",
        )
    ] + _openai_slice_catalog()
    _install_openai_listing(monkeypatch, ["gpt-5.4-2026-03-05", "gpt-5.5"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=catalog,
        )
    )
    # The snapshot's own record wins (no family fold, own name and date).
    assert [model.id for model in models] == ["gpt-5.5", "gpt-5.4-2026-03-05"]
    assert models[1].name == "GPT-5.4 Snapshot"
    assert models[1].release_date == "2026-01-05"


def test_invalid_snapshot_date_stays_plain_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["m", "m-2026-13-45"])
    catalog = [
        CatalogModel(
            id="m",
            name=None,
            reasoning=False,
            reasoning_options=(),
            tool_call=True,
            context_length=None,
            deprecated=False,
            family="f",
            release_date="2026-01-01",
        )
    ]
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=catalog,
        )
    )
    # "2026-13-45" is not a calendar date, so the id is no snapshot of "m".
    assert [model.id for model in models] == ["m", "m-2026-13-45"]


def test_non_chat_product_ids_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_openai_listing(
        monkeypatch,
        [
            "tts-1",
            "text-embedding-3-large",
            "gpt-4o-mini-transcribe",
            "omni-moderation-latest",
            "gpt-image-2.5-flare",
            "gpt-realtime-2.1",
            "gpt-live-1",
            "gpt-audio",
            "gpt-audio-1.5",
            "gpt-6.2-astra-healthcare",
        ],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
        )
    )
    assert models == []


def test_custom_endpoint_keeps_uncatalogued_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(
        monkeypatch,
        ["chat-latest", "gpt-5-search-api", "MiniMax-M3.1-Flash", "Qwen/Qwen3-32B"],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
        )
    )
    # Nothing catalog-known: a custom endpoint's models are never filtered
    # away by missing metadata.
    assert [model.id for model in models] == [
        "MiniMax-M3.1-Flash",
        "Qwen/Qwen3-32B",
        "chat-latest",
        "gpt-5-search-api",
    ]


def test_custom_endpoint_reads_route_windows_without_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, [
        {"id": "group/flash", "context_window": 1000000, "context_length": 2000000},
        {"id": "provider/flash", "context_length": 983040},
        {"id": "alias", "context_window": False, "context_length": 204800},
        {"id": "invalid", "context_window": -1, "context_length": "unknown"},
        {"id": "unknown", "context_window": True, "context_length": 0},
    ])
    models = asyncio.run(discover_models(
        protocol="openai", base_url="https://relay.example/v1", api_key="k",
    ))
    assert {model.id: model.context_window for model in models} == {
        "group/flash": 1000000, "provider/flash": 983040, "alias": 204800,
        "invalid": None, "unknown": None,
    }
    for model in models:
        if model.context_window is None:
            assert "context_window" not in model.to_config()


@pytest.mark.parametrize("window, expected", [(65536, 65536), (0, 131072), (None, 131072)])
def test_endpoint_window_precedes_catalog_when_valid(
    monkeypatch: pytest.MonkeyPatch, window: int | None, expected: int,
) -> None:
    _install_openai_listing(monkeypatch, [{"id": "glm-4.7", "context_window": window}])
    models = asyncio.run(discover_models(
        protocol="openai", base_url="https://api.example/v1", api_key="k",
        catalog_models=_catalog_models(),
    ))
    assert models[0].context_window == expected


def test_custom_endpoint_uses_live_levels_then_scoped_catalog_without_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    standard = [{"type": "effort", "values": ["medium", "high"]}]
    other = [{"type": "effort", "values": ["low"]}]
    catalog = ProviderCatalog({
        "other": {"api": "https://other.example/v1", "models": {
            "same": {"reasoning_options": other},
            "conflict": {"reasoning_options": other},
        }},
        "openai": {"models": {
            "same": {"reasoning_options": standard},
            "listed": {"reasoning_options": standard},
            "disabled": {"reasoning_options": standard},
            "plain": {"reasoning": False},
            "unlisted": {"reasoning_options": standard},
        }},
        "vendor": {"api": "https://vendor.example/v1", "models": {
            "conflict": {"reasoning_options": standard},
        }},
    })
    _install_openai_listing(monkeypatch, [
        "same", "other/same", "plain", "conflict", "private",
        {"id": "listed", "reasoning_options": other},
        {"id": "alias", "supported_reasoning_efforts": ["high", "", 123]},
        {"id": "disabled", "reasoning": False},
    ])
    models = asyncio.run(discover_models(
        protocol="openai", base_url="https://relay.example/v1", api_key="k",
        catalog=catalog,
    ))
    options = {model.id: list(model.reasoning_options) for model in models}
    assert options == {
        "same": standard, "other/same": other, "listed": other,
        "alias": [{"type": "effort", "values": ["high"]}],
        "plain": [], "disabled": [],
        "conflict": [{"type": "manual_effort"}], "private": [{"type": "manual_effort"}],
    }
    assert all(model.source == "endpoint" and model.name is None for model in models)


def test_anthropic_custom_endpoint_uses_supported_efforts(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": [{
            "id": "private",
            "capabilities": {"effort": {
                "supported": True, "low": {"supported": False},
                "medium": {"supported": True}, "max": {"supported": True},
            }},
        }]})

    _install_anthropic_listing(monkeypatch, handler)
    models = asyncio.run(discover_models(
        protocol="anthropic", base_url="https://relay.example", api_key="k",
    ))
    assert models[0].reasoning_options == ({"type": "effort", "values": ["medium", "max"]},)


def test_uncatalogued_models_drop_where_catalog_covers_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["gpt-6.2-astra", "gpt-5.5", "chat-latest"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=[
                CatalogModel(
                    id=known,
                    name=known,
                    reasoning=False,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                )
                for known in ("gpt-6.2-astra", "gpt-5.5")
            ],
        )
    )
    # Known (2) at least twice the unknown (1): the catalog evidently
    # describes this provider, so uncatalogued ids are what it leaves out.
    assert [model.id for model in models] == ["gpt-5.5", "gpt-6.2-astra"]


def test_uncatalogued_models_stay_while_catalog_is_sparse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["glm-5.3", "vendor-chat-a"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_glm_catalog_models(),
        )
    )
    # Known (1) below twice the unknown (1): the catalog does not describe
    # this endpoint, so its uncatalogued model stays.
    assert [model.id for model in models] == ["glm-5.3", "vendor-chat-a"]

    _install_openai_listing(
        monkeypatch, ["glm-5.3", "glm-5.3-flash", "glm-4.5-air", "vendor-chat-a"]
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_glm_catalog_models(),
        )
    )
    assert [model.id for model in models] == ["glm-5.3-flash", "glm-5.3", "glm-4.5-air"]


def test_word_list_applies_despite_catalog_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_openai_listing(monkeypatch, ["m-image"])
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=[
                CatalogModel(
                    id="m-image",
                    name="M Image Chat",
                    reasoning=True,
                    reasoning_options=(),
                    tool_call=True,
                    context_length=None,
                    deprecated=False,
                )
            ],
        )
    )
    # The word list wins: catalogs do list a few audio or transcription
    # models as chat models.
    assert models == []


def test_endpoint_discovery_realistic_openai_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real-shaped OpenAI listing slims to the offerable chat models."""
    _install_openai_listing(
        monkeypatch,
        [
            "gpt-6.1-terra",
            "gpt-6.1-terra-healthcare",
            "gpt-5.5",
            "gpt-5.5-pro",
            "gpt-5.4",
            "gpt-5.4-2026-03-05",
            "gpt-4.1",
            "gpt-4.1-2025-04-14",
            "gpt-4.1-security-preview",
            {"id": "gpt-5.4-nano", "shutdown_date": "2027-04-01"},
            "tts-1",
            "whisper-1",
            "gpt-realtime-2.1",
            "gpt-image-2.5-flare",
            "omni-moderation-latest",
            "chat-latest",
            "gpt-audio",
        ],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=_openai_slice_catalog(),
        )
    )
    # Dated releases first (newest to oldest): the older gpt generation
    # folds, each alias+snapshot pair keeps the alias, the model with a
    # published shutdown date drops, so do the healthcare, audio and other
    # non-chat ids, and the uncatalogued chat-latest and security-preview
    # drop because the catalog covers this endpoint.
    assert [model.id for model in models] == [
        "gpt-6.1-terra",
        "gpt-5.5",
        "gpt-5.5-pro",
        "gpt-4.1",
    ]


# ---- qualifier variants ------------------------------------------------------------


def _variant_model(
    model_id: str,
    *,
    family: str | None = "f",
    release_date: str | None = None,
    deprecated: bool = False,
    name: str | None = None,
) -> CatalogModel:
    """One catalog record for the qualifier-variant fixtures."""

    return CatalogModel(
        id=model_id,
        name=name or model_id,
        reasoning=True,
        reasoning_options=(),
        tool_call=True,
        context_length=None,
        deprecated=deprecated,
        family=family,
        release_date=release_date,
    )


def _discover_simple(
    monkeypatch: pytest.MonkeyPatch, listing: list[Any], catalog: list[CatalogModel]
) -> list[DiscoveredModel]:
    _install_openai_listing(monkeypatch, listing)
    return asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=catalog,
        )
    )


def test_variant_with_later_date_keeps_base_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01"),
        _variant_model("m-9-pro", release_date="2026-01-08"),
    ]
    models = _discover_simple(monkeypatch, ["m-9", "m-9-pro"], catalog)
    # The variant's effective date is its base's, so it neither folds nor
    # outranks the base despite its own later release date.
    assert [model.id for model in models] == ["m-9", "m-9-pro"]


def test_legacy_variant_folds_with_its_base_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01"),
        _variant_model("m-9-pro", release_date="2026-02-01"),
        _variant_model("m-10", release_date="2026-03-01"),
    ]
    models = _discover_simple(monkeypatch, ["m-9", "m-9-pro", "m-10"], catalog)
    # The variant folds even though its own date is newer than its base's.
    assert [model.id for model in models] == ["m-10"]


def test_digit_suffix_generation_still_folds_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01"),
        _variant_model("m-10", release_date="2026-03-01"),
    ]
    models = _discover_simple(monkeypatch, ["m-9", "m-10"], catalog)
    # A digit-only suffix is a new generation, not a variant.
    assert [model.id for model in models] == ["m-10"]


def test_uncataloged_variant_of_deprecated_base_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01", deprecated=True),
        _variant_model("m-10", release_date="2026-03-01"),
    ]
    models = _discover_simple(monkeypatch, ["m-9-pro"], catalog)
    # The variant inherits its base's lifecycle, deprecated flag included.
    assert models == []


def test_uncataloged_variant_folds_with_older_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01"),
        _variant_model("m-10", release_date="2026-03-01"),
    ]
    models = _discover_simple(monkeypatch, ["m-9-pro", "m-10"], catalog)
    # Inherited family and release date fold the variant with its base's
    # generation once a newer generation of the family is served too.
    assert [model.id for model in models] == ["m-10"]


def test_uncataloged_variant_of_newest_base_stays_lifecycle_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [_variant_model("m-9", release_date="2026-01-01", name="M9")]
    models = _discover_simple(monkeypatch, ["m-9", "m-9-pro"], catalog)
    # The variant trails its base with lifecycle metadata only: no name,
    # no reasoning capability is inherited.
    assert [model.id for model in models] == ["m-9", "m-9-pro"]
    assert models[0].name == "M9"
    assert models[0].reasoning is True
    assert models[1].name is None
    assert models[1].reasoning is False
    assert models[1].reasoning_options == ()
    assert models[1].release_date == "2026-01-01"


def test_region_marker_does_not_make_a_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [_variant_model("m", release_date="2026-01-01", name="M")]
    models = _discover_simple(monkeypatch, ["m", "m-0731@eu"], catalog)
    # Stripping "@eu" leaves a digit-only suffix: no variant inheritance,
    # so the id stays catalog-unknown and undated (sorted last).
    assert [model.id for model in models] == ["m", "m-0731@eu"]
    assert models[1].name is None
    assert models[1].release_date is None


def test_word_list_gates_variant_of_cataloged_chat_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model(
            "gpt-4o-mini", family="gpt-4o-mini", release_date="2024-05-01"
        )
    ]
    models = _discover_simple(monkeypatch, ["gpt-4o-mini-transcribe"], catalog)
    # The non-chat word list applies before qualifier inheritance.
    assert models == []


def test_catalog_fallback_applies_variant_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        _variant_model("m-9", release_date="2026-01-01"),
        _variant_model("m-9-pro", release_date="2026-01-08"),
        _variant_model("m-10", release_date="2026-03-01"),
        _variant_model("m-11", release_date="2026-04-01"),
        _variant_model("m-11-pro", release_date="2026-04-08"),
    ]
    _install_openai_listing(monkeypatch, FakeStatusError(404))
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            catalog_models=catalog,
        )
    )
    # Same effective dates as the endpoint path: m-9/m-9-pro/m-10 fold,
    # the newest generation keeps base and variant, base first.
    assert [model.id for model in models] == ["m-11", "m-11-pro"]
    assert all(model.source == "catalog" for model in models)


# ---- retained first-party ids ------------------------------------------------------


_FLASH_EFFORT: tuple[Mapping[str, Any], ...] = (
    {"type": "effort", "values": ["low", "medium", "high", "xhigh", "max"]},
)


def _minimax_catalog_models(*, m27_deprecated: bool = True) -> list[CatalogModel]:
    """A MiniMax-shaped catalog slice: the ``minimax-m`` line and its flash line."""

    def model(
        model_id: str,
        *,
        family: str,
        release_date: str,
        deprecated: bool = False,
        reasoning_options: tuple[Mapping[str, Any], ...] = (),
        context_length: int = 204800,
    ) -> CatalogModel:
        return CatalogModel(
            id=model_id,
            name=model_id,
            reasoning=True,
            reasoning_options=reasoning_options,
            tool_call=True,
            context_length=context_length,
            deprecated=deprecated,
            family=family,
            release_date=release_date,
        )

    return [
        model("MiniMax-M2.5", family="minimax-m", release_date="2026-02-12", deprecated=True),
        model(
            "MiniMax-M2.7",
            family="minimax-m",
            release_date="2026-03-18",
            deprecated=m27_deprecated,
        ),
        model(
            "MiniMax-M2.7-highspeed",
            family="minimax-m",
            release_date="2026-03-18",
            deprecated=True,
        ),
        model("MiniMax-M3", family="minimax-m", release_date="2026-06-01", deprecated=True),
        model("MiniMax-M4", family="minimax-m", release_date="2026-12-03"),
        model(
            "MiniMax-M3.1-Flash",
            family="minimax-m-flash",
            release_date="2026-10-19",
            reasoning_options=_FLASH_EFFORT,
            context_length=1000000,
        ),
    ]


_MINIMAX_LISTING = [
    "MiniMax-M2.5",
    "MiniMax-M2.7",
    "MiniMax-M2.7-highspeed",
    "MiniMax-M3",
    "MiniMax-M4",
    "MiniMax-M3.1-Flash",
]


def _discover_minimax(
    monkeypatch: pytest.MonkeyPatch,
    *,
    catalog_provider_id: str | None,
    m27_deprecated: bool = True,
) -> list[DiscoveredModel]:
    _install_anthropic_listing(
        monkeypatch,
        lambda request: httpx2.Response(
            200, json={"data": [{"id": item} for item in _MINIMAX_LISTING]}
        ),
    )
    return asyncio.run(
        discover_models(
            protocol="anthropic",
            base_url="https://api.minimax.cn/anthropic/v1",
            api_key="k",
            catalog_models=_minimax_catalog_models(m27_deprecated=m27_deprecated),
            catalog_provider_id=catalog_provider_id,
        )
    )


@pytest.mark.parametrize(
    "catalog_provider_id",
    ["minimax", "minimax-coding-plan", "minimax-cn", "minimax-cn-coding-plan"],
)
def test_minimax_first_party_keeps_retained_m27(
    monkeypatch: pytest.MonkeyPatch, catalog_provider_id: str
) -> None:
    models = _discover_minimax(monkeypatch, catalog_provider_id=catalog_provider_id)
    # MiniMax-M2.7 survives the deprecation mark and the minimax-m fold on
    # every MiniMax first-party provider; the other retired generations and
    # the -highspeed variant still drop.
    assert [model.id for model in models] == [
        "MiniMax-M4",
        "MiniMax-M3.1-Flash",
        "MiniMax-M2.7",
    ]
    retained = models[2]
    assert retained.source == "endpoint"
    assert retained.name == "MiniMax-M2.7"
    assert retained.reasoning is True
    # The provider serves the id with MiniMax-M3.1-Flash, so the id offers
    # that model's thinking levels; name, release date and window stay its own.
    assert retained.reasoning_options == _FLASH_EFFORT
    assert retained.release_date == "2026-03-18"
    assert retained.context_window == 204800


@pytest.mark.parametrize("catalog_provider_id", [None, "some-router"])
def test_retained_m27_is_minimax_only(
    monkeypatch: pytest.MonkeyPatch, catalog_provider_id: str | None
) -> None:
    models = _discover_minimax(monkeypatch, catalog_provider_id=catalog_provider_id)
    # Without a MiniMax first-party provider the deprecated id drops as before.
    assert [model.id for model in models] == ["MiniMax-M4", "MiniMax-M3.1-Flash"]


def test_retained_m27_survives_the_family_fold_without_deprecation_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = _discover_minimax(
        monkeypatch, catalog_provider_id="minimax-cn", m27_deprecated=False
    )
    # Not deprecated, the older release would still fold into MiniMax-M4.
    assert [model.id for model in models] == [
        "MiniMax-M4",
        "MiniMax-M3.1-Flash",
        "MiniMax-M2.7",
    ]


def test_catalog_fallback_keeps_retained_m27(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_anthropic_listing(
        monkeypatch, lambda request: httpx2.Response(404, json={"error": {}})
    )
    models = asyncio.run(
        discover_models(
            protocol="anthropic",
            base_url="https://api.minimax.cn/anthropic/v1",
            api_key="k",
            catalog_models=_minimax_catalog_models(),
            catalog_provider_id="minimax-cn",
        )
    )
    # The fallback list applies the same exception as the endpoint listing,
    # the routed model's thinking levels included.
    assert [model.id for model in models] == [
        "MiniMax-M4",
        "MiniMax-M3.1-Flash",
        "MiniMax-M2.7",
    ]
    assert all(model.source == "catalog" for model in models)
    assert models[2].reasoning_options == _FLASH_EFFORT
    assert models[2].context_window == 204800


def test_retained_m27_without_routed_model_keeps_its_own_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_anthropic_listing(
        monkeypatch,
        lambda request: httpx2.Response(
            200, json={"data": [{"id": item} for item in _MINIMAX_LISTING]}
        ),
    )
    models = asyncio.run(
        discover_models(
            protocol="anthropic",
            base_url="https://api.minimax.cn/anthropic/v1",
            api_key="k",
            catalog_models=[
                model
                for model in _minimax_catalog_models()
                if model.id != "MiniMax-M3.1-Flash"
            ],
            catalog_provider_id="minimax-cn",
        )
    )
    # The catalog does not list the routed model: the retained id falls back
    # to its own record, which carries no thinking levels.
    assert [model.id for model in models] == ["MiniMax-M4", "MiniMax-M2.7"]
    assert models[1].reasoning is True
    assert models[1].reasoning_options == ()


def test_routed_levels_reach_the_retained_id_only() -> None:
    catalog = {model.id: model for model in _minimax_catalog_models()}
    m27, m4 = catalog["MiniMax-M2.7"], catalog["MiniMax-M4"]
    retained = frozenset({"MiniMax-M2.7"})

    def metadata(model_id: str, kept: frozenset[str]) -> tuple[bool, tuple[Any, ...]]:
        return provider_models._reasoning_metadata(
            model_id, catalog[model_id], catalog, retained=kept
        )

    # Only the id retained for this provider is routed; another id on the
    # same provider, or the same id on a provider that does not route it,
    # keeps its own record.
    assert metadata("MiniMax-M2.7", retained) == (True, _FLASH_EFFORT)
    assert metadata("MiniMax-M2.7", frozenset()) == (True, ())
    assert metadata("MiniMax-M4", retained) == (True, ())


def test_decision_discovery_uses_type_and_protocol_without_chat_folding(monkeypatch):
    from snow_agent.core.agent_decisions import DecisionKey, discover_decisions

    _install_openai_listing(monkeypatch, [
        {"id": "chat", "type": "chat"},
        {"id": "jev-1.14", "type": "decision", "api": {"systemone": {}}},
        {"id": "jev-1.16", "type": "decision", "api": {"systemone": {}}},
        {"id": "jev-1.16", "type": "decision"},
        {"id": "new-name", "type": "decision"},
        {"id": "other-protocol", "type": "decision", "api": {"other": {}}},
        {"id": "old", "type": "decision", "shutdown_date": "2024-01-01"},
        {"id": "vectors", "type": "embedding"},
        {"id": "unknown-decision"},
        {"id": "fake-decision", "type": "chat"},
    ])
    found = asyncio.run(discover_decisions("opencode-go", DecisionKey("test"), ()))
    assert [d.model for d in found.models] == ["jev-1.14", "jev-1.16", "new-name"]
    chat = asyncio.run(discover_models(
        protocol="openai", base_url="https://example.com/v1", api_key="test",
    ))
    assert {item.id for item in chat} == {"chat", "unknown-decision", "fake-decision"}
