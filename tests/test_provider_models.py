"""Offline tests for live provider model discovery.

The openai SDK client and the anthropic SDK client seams are replaced
with fakes, so no network access happens. Async entry points run through
``asyncio.run`` (plain pytest, no asyncio plugin).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from snow_agent.core import provider_models
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import _anthropic_base_url
from snow_agent.core.provider_catalog import CatalogModel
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
        model("glm-tts", tool_call=False, text_chat=False),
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
            "glm-tts",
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
    # and non-chat models drop; unknown ids and family members without a
    # release date stay; newest release first, unknown dates last.
    assert [model.id for model in models] == [
        "glm-5.3-flash",
        "glm-5.3",
        "glm-4.5-air",
        "glm-nodate",
        "glm-unknown-to-catalog",
    ]
    assert all(model.source == "endpoint" for model in models)
    assert models[0].release_date == "2026-08-26"
    assert models[1].name == "glm-5.3"


def test_endpoint_discovery_drops_shutdown_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    today = date.today().isoformat()
    _install_openai_listing(
        monkeypatch,
        [
            {"id": "m-dead", "shutdown_date": "2020-01-01"},
            {"id": "m-dying-today", "shutdown_date": today},
            {"id": "m-live", "shutdown_date": "2099-06-01"},
        ],
    )
    models = asyncio.run(
        discover_models(
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
        )
    )
    # A shutdown date that has arrived (or is today) retires the model;
    # only future shutdown dates survive and carry the annotation.
    by_id = {model.id: model for model in models}
    assert set(by_id) == {"m-live"}
    assert by_id["m-live"].retire_date == "2099-06-01"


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
            ],
        )
    )
    # Equal release dates (alias + dated snapshot) both stay in id order;
    # the superseded generation drops; models without dates sort last.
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
