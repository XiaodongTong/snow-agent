"""WebSearch: provider components, default-then-failover and stopping.

The provider cases run the real ``httpx2`` transport against the loopback
server in ``tests/_web_harness.py``, which stands in for both search
services through the providers' ``endpoint`` attribute. The scripted bodies
follow each service's documented response shape. Nothing contacts the network.
"""

from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from _web_harness import LocalWeb
from snow_agent.core import agent_web_tools, web_http, web_search
from snow_agent.core.agent_web_tools import WebTools
from snow_agent.core.search_config import (
    load_search_config,
    remove_search_provider,
    resolve_search_config_path,
    save_search_provider,
    set_default_search_provider,
)
from snow_agent.core.search_providers import SEARCH_PROVIDERS

KEYS = {"exa": "exa-SECRET-KEY-0f1e2d", "tavily": "tvly-SECRET-KEY-9a8b7c"}
QUERY = "latest ai news"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty private configuration directory, no proxies, real endpoints off."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    return config_dir


@pytest.fixture
def web() -> LocalWeb:
    server = LocalWeb()
    yield server
    server.close()


@pytest.fixture
def tools() -> WebTools:
    return WebTools()


@pytest.fixture
def log_text():
    """Capture snow_agent diagnostics into a buffer for the hygiene assertions."""
    logger = logging.getLogger("snow_agent")
    previous_level, previous_handlers = logger.level, list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield stream
    logger.removeHandler(handler)
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


def search(tools: WebTools, query: str = QUERY, **params: Any) -> dict:
    return tools.execute("WebSearch", {"query": query, **params})


def configure(*providers: str) -> Path:
    """Store an inline key for each named provider."""
    path = resolve_search_config_path()
    for provider_id in providers:
        save_search_provider(path, provider_id, api_key=KEYS[provider_id])
    return path


def point(monkeypatch: pytest.MonkeyPatch, web: LocalWeb, provider_id: str, **route: Any) -> str:
    """Route one provider at the loopback server and script its response."""
    path = f"/search/{provider_id}/{len(web.routes)}"
    web.add(path, **route)
    monkeypatch.setattr(SEARCH_PROVIDERS[provider_id], "endpoint", web.url(path))
    return path


def json_route(payload: Any, status: int = 200) -> dict:
    return {
        "status": status,
        "ctype": "application/json",
        "body": json.dumps(payload).encode("utf-8"),
    }


def ok_route(provider_id: str, results: list | None = None) -> dict:
    """A successful response in the provider's documented shape."""
    if provider_id == "exa":
        return json_route(
            {
                "requestId": "req_exa_1",
                "results": results
                if results is not None
                else [
                    {
                        "title": f"Exa: {QUERY}",
                        "url": "https://exa.example/one",
                        "text": "Exa snippet " * 40,
                        "summary": "",
                        "highlights": ["unused"],
                        "publishedDate": "2026-11-01T00:00:00.000Z",
                        "author": "Exa Author",
                        "id": "https://exa.example/one",
                    }
                ],
                "costDollars": {"total": 0.005, "search": {"neural": 0.005}},
            }
        )
    return json_route(
        {
            "query": QUERY,
            "follow_up_questions": None,
            "answer": None,
            "images": [],
            "results": results
            if results is not None
            else [
                {
                    "url": "https://tavily.example/one",
                    "title": f"Tavily: {QUERY}",
                    "content": "Tavily snippet",
                    "score": 0.81,
                    "raw_content": None,
                    "id": "50e9fe-00",
                }
            ],
            "response_time": 0.2,
            "request_id": "req_tavily_1",
        }
    )


EXA_RESULT = {
    "title": f"Exa: {QUERY}",
    "url": "https://exa.example/one",
    "snippet": ("Exa snippet " * 40).strip(),
    "published_date": "2026-11-01T00:00:00.000Z",
}
TAVILY_RESULT = {
    "title": f"Tavily: {QUERY}",
    "url": "https://tavily.example/one",
    "snippet": "Tavily snippet",
}


# ---- registry and contract ------------------------------------------------------------


def test_supported_provider_list_follows_the_connected_components(capsys) -> None:
    from snow_agent.core.capabilities import find_command

    ids = tuple(SEARCH_PROVIDERS)
    assert ids == ("exa", "tavily")
    # The help text is rendered from the registry: it names exactly the ids
    # the components register, so connecting one more updates every listing.
    for path in (("agent", "search"), ("agent", "search", "list"), ("agent", "search", "add")):
        listed = re.search(r"Supported providers: ([a-z, ]+)\.", find_command(path).details)
        assert listed is not None, path
        assert listed.group(1).split(", ") == list(ids)


def test_websearch_schema_and_limit_bounds(tools: WebTools) -> None:
    schema = tools.schemas()[1]
    assert schema["name"] == "WebSearch"
    assert schema["parameters"]["required"] == ["query"]
    assert schema["parameters"]["additionalProperties"] is False
    limit = schema["parameters"]["properties"]["limit"]
    assert (limit["minimum"], limit["maximum"]) == (1, 10)
    for params in ({}, {"query": "  "}, {"query": "x", "limit": 0}, {"query": "x", "limit": 11}):
        assert tools.execute("WebSearch", params)["error"]["code"] == "invalid_params"
    missing = tools.execute("WebSearch", {"q": "x"})["error"]["message"]
    assert missing == (
        "Missing required parameter 'query'. Accepted parameters: query (required), limit."
    )
    # an undeclared key is not what fails the call: the declared one is checked
    out_of_range = tools.execute("WebSearch", {"query": "x", "limit": 11, "count": 5})
    assert out_of_range["error"]["code"] == "invalid_params"
    assert "'limit'" in out_of_range["error"]["message"]


def test_every_failure_category_has_a_recovery_step() -> None:
    categories = set(web_search.FAILOVER_CATEGORIES) | {web_search.CATEGORY_INVALID_REQUEST}
    assert categories == set(web_search._RECOVERY)
    assert set(web_search._TRANSPORT_CATEGORY.values()) <= categories


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, "auth_failed"),
        (403, "auth_failed"),
        (429, "rate_limited"),
        (402, "quota_exhausted"),
        (432, "quota_exhausted"),
        (433, "quota_exhausted"),
        (500, "server_error"),
        (503, "server_error"),
        (404, "server_error"),
        (434, "server_error"),
        (400, "invalid_request"),
        (422, "invalid_request"),
    ],
)
def test_classify_status(status: int, category: str) -> None:
    assert web_search.classify_status(status) == category


# ---- provider requests and normalisation ---------------------------------------------


def test_each_provider_builds_its_own_request_and_normalises_to_one_shape(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    exa_path = point(monkeypatch, web, "exa", **ok_route("exa"))
    data = search(tools, limit=3)["data"]
    assert data["provider"] == "exa"
    assert data["results"] == [EXA_RESULT]
    request = web.seen(exa_path)[0]
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {KEYS['exa']}"
    assert request.headers["content-type"] == "application/json"
    assert request.json == {
        "query": QUERY,
        "numResults": 3,
        "contents": {"text": {"maxCharacters": 1000}},
    }

    set_default_search_provider(resolve_search_config_path(), "tavily")
    tavily_path = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    data = search(tools)["data"]
    assert data["provider"] == "tavily"
    assert data["results"] == [TAVILY_RESULT]
    request = web.seen(tavily_path)[0]
    assert request.headers["authorization"] == f"Bearer {KEYS['tavily']}"
    assert request.json == {"query": QUERY, "max_results": 5}


def test_default_limit_is_five_and_the_provider_gets_the_requested_count(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa")
    path = point(monkeypatch, web, "exa", **ok_route("exa"))
    assert search(tools)["ok"] is True
    assert search(tools, limit=10)["ok"] is True
    assert [request.json["numResults"] for request in web.seen(path)] == [5, 10]


def test_results_drop_entries_without_a_url_and_fill_missing_text(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa")
    point(
        monkeypatch,
        web,
        "exa",
        **ok_route(
            "exa",
            results=[
                {"url": "https://exa.example/no-title", "highlights": ["only a highlight"]},
                {"title": "no url at all", "text": "orphan"},
                {"url": "https://exa.example/summary", "summary": "from summary"},
                {"url": "https://exa.example/long", "text": "x" * 5000},
                "not a mapping",
                {"url": 42},
            ],
        ),
    )
    results = search(tools)["data"]["results"]
    assert [item["url"] for item in results] == [
        "https://exa.example/no-title",
        "https://exa.example/summary",
        "https://exa.example/long",
    ]
    assert results[0]["title"] == "https://exa.example/no-title"
    assert results[0]["snippet"] == "only a highlight"
    assert results[1]["snippet"] == "from summary"
    assert len(results[2]["snippet"]) == 1000
    assert set(results[0]) == {"title", "url", "snippet"}  # no empty published_date key


# ---- no provider configured ------------------------------------------------------------


def test_without_a_provider_the_tool_reports_how_to_configure_one(
    tools: WebTools, web: LocalWeb
) -> None:
    result = search(tools)
    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == "web_search_unconfigured"
    assert "exa, tavily" in error["message"]
    steps = "\n".join(error["next_steps"])
    assert "snow-agent agent search list" in steps
    assert "snow-agent agent search add --provider ID --api-key-stdin" in steps
    assert "/connect" in steps and "→ for Web Search" in steps
    assert web.requests == []  # guidance, not a network attempt


def test_a_broken_configuration_is_a_structured_error_not_a_crash(
    tools: WebTools, isolated: Path
) -> None:
    (isolated / "config.yaml").write_text("web_search:\n  providers: 5\n", encoding="utf-8")
    result = search(tools)
    assert result["error"]["code"] == "search_config_invalid"
    assert result["error"]["next_steps"]


def test_entries_of_unknown_providers_are_ignored_but_mentioned(
    isolated: Path, tools: WebTools
) -> None:
    (isolated / "config.yaml").write_text(
        "web_search:\n  providers:\n    - id: bravesearch\n      api_key: bsk-xyz\n", encoding="utf-8"
    )
    config = load_search_config()
    assert config.entries == () and config.unknown_ids == ("bravesearch",)
    error = search(tools)["error"]
    assert error["code"] == "web_search_unconfigured"
    assert "bravesearch" in error["message"]


# ---- default provider -------------------------------------------------------------------


def test_the_only_configured_provider_is_the_default_and_is_used(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("tavily")
    path = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    assert search(tools)["data"]["provider"] == "tavily"
    assert load_search_config().default_id == "tavily"
    assert [request.path for request in web.requests] == [path]


def test_search_tries_the_default_first_and_the_rest_in_configuration_order(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    exa = point(monkeypatch, web, "exa", **ok_route("exa"))
    tavily = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    # No explicit default: the first configured entry goes first.
    assert search(tools)["data"]["provider"] == "exa"
    set_default_search_provider(resolve_search_config_path(), "tavily")
    assert search(tools)["data"]["provider"] == "tavily"
    assert [request.path for request in web.requests] == [exa, tavily]

    # Failover tries the other configured provider after the default.
    web.add(tavily, **json_route({}, status=429))
    data = search(tools)["data"]
    assert (data["provider"], data["fell_back"]) == ("exa", True)
    assert [request.path for request in web.requests[2:]] == [tavily, exa]
    assert data["failed"] == [
        {
            "provider": "tavily",
            "category": "rate_limited",
            "status_code": 429,
            "detail": "HTTP 429.",
            "next_step": "the provider throttled the request; retry after a short wait.",
        }
    ]


# ---- failover ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "category", "status"),
    [
        ({"status": 429}, "rate_limited", 429),
        ({"status": 401}, "auth_failed", 401),
        ({"status": 403}, "auth_failed", 403),
        ({"status": 402}, "quota_exhausted", 402),
        ({"status": 503}, "server_error", 503),
        (
            {"status": 200, "ctype": "text/html", "body": b"<html>not json</html>"},
            "server_error",
            200,
        ),
        (
            {"status": 200, "ctype": "application/json", "body": b'{"unexpected": true}'},
            "server_error",
            200,
        ),
    ],
)
def test_service_faults_switch_to_the_other_provider_and_say_what_failed(
    web: LocalWeb,
    monkeypatch: pytest.MonkeyPatch,
    tools: WebTools,
    failure: dict,
    category: str,
    status: int,
) -> None:
    configure("exa", "tavily")
    broken = point(
        monkeypatch, web, "exa", **{"ctype": "application/json", "body": b"{}", **failure}
    )
    working = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    result = search(tools)
    assert result["ok"] is True, result
    data = result["data"]
    assert data["provider"] == "tavily" and data["fell_back"] is True
    assert data["results"] == [TAVILY_RESULT]
    assert [request.path for request in web.requests] == [broken, working]
    failed = data["failed"]
    assert len(failed) == 1
    assert (failed[0]["provider"], failed[0]["category"]) == ("exa", category)
    assert failed[0]["status_code"] == status
    assert failed[0]["next_step"]


def test_an_unreachable_or_timing_out_provider_switches(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    monkeypatch.setattr(SEARCH_PROVIDERS["exa"], "endpoint", "http://127.0.0.1:1/search")
    point(monkeypatch, web, "tavily", **ok_route("tavily"))
    data = search(tools)["data"]
    assert (data["provider"], data["failed"][0]["category"]) == ("tavily", "unreachable")
    assert data["failed"][0]["status_code"] is None

    # A provider that answers too slowly counts as unreachable too.
    monkeypatch.setattr(web_http, "WEB_READ_TIMEOUT", 0.5)
    point(monkeypatch, web, "exa", **{**json_route({}), "delay": 5.0})
    web.requests.clear()
    started = time.monotonic()
    data = search(tools)["data"]
    assert time.monotonic() - started < 4.0
    assert (data["provider"], data["failed"][0]["category"]) == ("tavily", "unreachable")
    assert "timed out" in data["failed"][0]["detail"]


def test_an_unreadable_key_counts_as_a_credential_fault_and_switches(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    path = resolve_search_config_path()
    save_search_provider(path, "exa", api_key_file="missing.key")
    save_search_provider(path, "tavily", api_key=KEYS["tavily"])
    working = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    data = search(tools)["data"]
    assert data["provider"] == "tavily"
    assert data["failed"][0]["category"] == "auth_failed"
    assert "missing, blank or unreadable" in data["failed"][0]["detail"]
    assert [request.path for request in web.requests] == [working]  # exa was never called


def test_empty_results_are_a_success_and_never_switch(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    empty = point(monkeypatch, web, "exa", **ok_route("exa", results=[]))
    point(monkeypatch, web, "tavily", **ok_route("tavily"))
    result = search(tools)
    assert result["ok"] is True
    assert result["data"] == {
        "query": QUERY,
        "provider": "exa",
        "results": [],
        "fell_back": False,
        "failed": [],
    }
    assert [request.path for request in web.requests] == [empty]


@pytest.mark.parametrize("status", [400, 422])
def test_a_rejected_query_is_returned_without_trying_another_provider(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools, status: int
) -> None:
    configure("exa", "tavily")
    rejected = point(monkeypatch, web, "exa", **json_route({}, status=status))
    point(monkeypatch, web, "tavily", **ok_route("tavily"))
    result = search(tools, query="!!!")
    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == "web_search_rejected"
    assert error["provider"] == "exa" and f"HTTP {status}" in error["message"]
    assert error["failures"][0]["category"] == "invalid_request"
    assert [request.path for request in web.requests] == [rejected]


def test_when_every_provider_fails_the_error_lists_each_with_a_recovery_step(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    point(monkeypatch, web, "exa", **json_route({}, status=401))
    point(monkeypatch, web, "tavily", **json_route({}, status=432))
    result = search(tools)
    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == "web_search_failed"
    assert error["failures"] == [
        {
            "provider": "exa",
            "category": "auth_failed",
            "status_code": 401,
            "detail": "HTTP 401.",
            "next_step": "the provider rejected the API key; replace it with"
            " 'snow-agent agent search add --provider exa --api-key-stdin'.",
        },
        {
            "provider": "tavily",
            "category": "quota_exhausted",
            "status_code": 432,
            "detail": "HTTP 432.",
            "next_step": "the account's quota or credits are used up; top up or upgrade"
            f" the plan at {SEARCH_PROVIDERS['tavily'].key_url}.",
        },
    ]
    steps = "\n".join(error["next_steps"])
    assert "exa: auth_failed" in steps and "tavily: quota_exhausted" in steps
    assert "snow-agent agent search list" in steps


def test_failover_runs_through_every_provider_in_order(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("tavily", "exa")
    set_default_search_provider(resolve_search_config_path(), "tavily")
    first = point(monkeypatch, web, "tavily", **json_route({}, status=429))
    second = point(monkeypatch, web, "exa", **ok_route("exa"))
    data = search(tools)["data"]
    assert data["provider"] == "exa"
    assert [item["category"] for item in data["failed"]] == ["rate_limited"]
    assert [request.path for request in web.requests] == [first, second]


# ---- configuration changes apply at once -----------------------------------------------


def test_a_provider_added_during_a_session_serves_the_next_call(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    """The same tool instance, no restart: configure inside the session."""
    point(monkeypatch, web, "tavily", **ok_route("tavily"))
    assert search(tools)["error"]["code"] == "web_search_unconfigured"
    configure("tavily")
    assert search(tools)["data"]["provider"] == "tavily"
    configure("exa")
    point(monkeypatch, web, "exa", **ok_route("exa"))
    assert search(tools)["data"]["provider"] == "tavily"  # the default did not move
    set_default_search_provider(resolve_search_config_path(), "exa")
    assert search(tools)["data"]["provider"] == "exa"
    remove_search_provider(resolve_search_config_path(), "exa")
    assert search(tools)["data"]["provider"] == "tavily"


# ---- secrets and queries stay out of results and logs -----------------------------------


def test_keys_and_queries_never_reach_results_or_logs(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools, log_text: io.StringIO
) -> None:
    configure("exa", "tavily")
    point(monkeypatch, web, "exa", **json_route({}, status=401))
    point(monkeypatch, web, "tavily", **json_route({}, status=503))
    secret_query = "query-secret-7c6b5a"
    assert "SECRET-KEY" not in json.dumps(search(tools, query=secret_query))
    assert len(web.requests) == 2
    logged = log_text.getvalue()
    assert "SECRET-KEY" not in logged
    assert secret_query not in logged
    assert "agent_web_search" in logged and "auth_failed" in logged


# ---- stopping --------------------------------------------------------------------------


def _stop_mid_search(tools: WebTools, *, wait_for) -> dict:
    box: dict = {}

    def run() -> None:
        box["result"] = search(tools)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    wait_for()
    started = time.monotonic()
    tools.interrupt()
    worker.join(timeout=10.0)
    box["elapsed"] = time.monotonic() - started
    return box


def test_stop_ends_a_slow_default_provider_without_trying_the_next_one(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    slow = point(monkeypatch, web, "exa", **{**ok_route("exa"), "delay": 20.0})
    other = point(monkeypatch, web, "tavily", **ok_route("tavily"))
    box = _stop_mid_search(tools, wait_for=lambda: web.wait_hit(slow))
    assert box["elapsed"] < 2.0, box["elapsed"]
    assert box["result"]["error"]["code"] == "cancelled"
    assert [request.path for request in web.requests] == [slow]  # tavily never contacted
    assert web.seen(other) == []


def test_stop_during_the_switch_ends_the_call(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa", "tavily")
    point(monkeypatch, web, "exa", **json_route({}, status=429))
    slow = point(monkeypatch, web, "tavily", **{**ok_route("tavily"), "delay": 20.0})
    box = _stop_mid_search(tools, wait_for=lambda: web.wait_hit(slow))
    assert box["elapsed"] < 2.0, box["elapsed"]
    assert box["result"]["error"]["code"] == "cancelled"


def test_an_interrupt_before_the_call_starts_prevents_any_request(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch, tools: WebTools
) -> None:
    configure("exa")
    point(monkeypatch, web, "exa", **ok_route("exa"))
    validate = agent_web_tools._validate_params

    def stop(schema, params):
        tools.interrupt()
        return validate(schema, params)

    monkeypatch.setattr(agent_web_tools, "_validate_params", stop)
    assert search(tools)["error"]["code"] == "cancelled"
    assert web.requests == []
