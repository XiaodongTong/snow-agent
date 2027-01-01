"""CLI acceptance tests for ``snow-agent agent search`` and the WebSearch wiring.

The search commands are offline, so they run through the real CLI against an
isolated configuration directory. Key material is a planted marker: it may
only reach the configuration file, never stdout, stderr or the log. The
``snow -p`` cases drive the real loop and tools through the scripted
adapter seam used by ``tests/test_agent_cli.py``.
"""

from __future__ import annotations

import io
import json
import logging
import socket
import types
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import assert_private
from _web_harness import LocalWeb
from snow_agent.cli import app as cli_app
from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop, services
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall
from snow_agent.core.search_providers import SEARCH_PROVIDERS

SEARCH_KEY = "tvly-SEARCH-KEY-MARKER-4d5e6f"
REPLACED_KEY = "tvly-REPLACED-KEY-MARKER-112233"
FILE_KEY = "exa-FILE-KEY-MARKER-7a8b9c"
EXA_KEY = "exa-INLINE-KEY-MARKER-556677"
MODELS_YAML = """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env
"""


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, _err = cli(capsys, *args)
    assert code == 0, out
    return code, json.loads(out)


def json_error(capsys, *args: str) -> dict:
    code, out, _err = cli(capsys, *args)
    assert code == 1, out
    return json.loads(out)["error"]


def pipe(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Replace stdin with a pipe carrying ``text``."""
    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(text.encode()), isatty=lambda: False
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)


def add(capsys, monkeypatch: pytest.MonkeyPatch, provider_id: str, key: str = SEARCH_KEY) -> dict:
    """Configure one provider from stdin and return the JSON result."""
    pipe(monkeypatch, f"{key}\n")
    _code, payload = json_out(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        provider_id,
        "--api-key-stdin",
        "--json",
    )
    return payload


def stored(snow_config: Path) -> str:
    return (snow_config / "config.yaml").read_text(encoding="utf-8")


@pytest.fixture
def log_text():
    """Capture snow_agent diagnostics for the hygiene assertions."""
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


@pytest.fixture
def models(tmp_path: Path) -> tuple[Path, Path]:
    """A one-entry models.yaml with its key file, plus a workspace directory."""
    config_dir = tmp_path / "llm"
    config_dir.mkdir()
    (config_dir / "k.env").write_text("MODEL-KEY\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(MODELS_YAML, encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return yaml_path, workspace


# ---- list ------------------------------------------------------------------------------


def test_search_list_reports_every_connected_provider_and_the_default(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, payload = json_out(capsys, "agent", "search", "list", "--json")
    assert code == 0
    assert payload == {
        "schema_version": 1,
        "ok": True,
        "config_path": str(snow_config / "config.yaml"),
        "default_provider": None,
        "providers": [
            {
                "id": "exa",
                "name": "Exa",
                "doc_url": "https://dashboard.exa.ai/api-keys",
                "configured": False,
                "default": False,
                "key_source": None,
            },
            {
                "id": "tavily",
                "name": "Tavily",
                "doc_url": "https://app.tavily.com/home",
                "configured": False,
                "default": False,
                "key_source": None,
            },
        ],
        "unrecognized": [],
    }

    add(capsys, monkeypatch, "tavily")
    _code, payload = json_out(capsys, "agent", "search", "list", "--json")
    assert payload["default_provider"] == "tavily"
    tavily = next(item for item in payload["providers"] if item["id"] == "tavily")
    assert (tavily["configured"], tavily["default"], tavily["key_source"]) == (
        True,
        True,
        "inline",
    )

    code, out, err = cli(capsys, "agent", "search", "list")
    assert code == 0 and err == ""
    assert "exa" in out and "not configured" in out and "tavily" in out and "[default]" in out


def test_search_list_never_reads_keys_or_touches_the_network(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing works with sockets disabled and key files unreadable."""
    snow_config.mkdir(parents=True)
    (snow_config / "exa.key").write_text("FILE-KEY-MATERIAL\n", encoding="utf-8")
    (snow_config / "config.yaml").write_text(
        "web_search:\n  providers:\n"
        "    - id: tavily\n"
        "      api_key: INLINE-KEY-MATERIAL\n"
        "    - id: exa\n"
        "      api_key_file: exa.key\n",
        encoding="utf-8",
    )

    def no_socket(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("listing must not open a socket")

    real_read_bytes = Path.read_bytes

    def guarded_read_bytes(self: Path, *args: Any, **kwargs: Any) -> bytes:
        if self.suffix == ".key":
            raise AssertionError("listing must not read a key file")
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    code, payload = json_out(capsys, "agent", "search", "list", "--json")
    assert code == 0
    assert [item["key_source"] for item in payload["providers"]] == ["file", "inline"]
    dumped = json.dumps(payload)
    assert "INLINE-KEY-MATERIAL" not in dumped and "FILE-KEY-MATERIAL" not in dumped


# ---- add -------------------------------------------------------------------------------


def test_search_add_stores_the_key_and_names_the_only_provider_default(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch, log_text: io.StringIO
) -> None:
    pipe(monkeypatch, f"  {SEARCH_KEY}\n")
    code, payload = json_out(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        "tavily",
        "--api-key-stdin",
        "--json",
    )
    assert code == 0
    assert payload == {
        "schema_version": 1,
        "ok": True,
        "config_path": str(snow_config / "config.yaml"),
        "default_provider": "tavily",
        "provider": {
            "id": "tavily",
            "name": "Tavily",
            "doc_url": SEARCH_PROVIDERS["tavily"].key_url,
            "configured": True,
            "default": True,
            "key_source": "inline",
        },
    }
    assert "api_key: " + SEARCH_KEY.strip() in stored(snow_config)  # trimmed, inline
    assert "default_provider: tavily" in stored(snow_config)
    assert_private((snow_config / "config.yaml"), 0o600)

    # The key reached the file and nothing else.
    _code, out, err = cli(capsys, "agent", "search", "list")
    assert SEARCH_KEY not in out + err + log_text.getvalue()

    # Text mode; a second provider leaves the default where it is.
    pipe(monkeypatch, f"{SEARCH_KEY}\n")
    code, out, err = cli(capsys, "agent", "search", "add", "--provider", "exa", "--api-key-stdin")
    assert code == 0 and err == ""
    assert "Saved the Exa credential" in out and "an inline key" in out
    assert "it is the default" not in out
    assert SEARCH_KEY not in out


def test_search_add_can_reference_a_key_file_instead_of_copying_it(
    snow_config: Path, tmp_path: Path, capsys
) -> None:
    key_file = tmp_path / "keys" / "exa.key"
    key_file.parent.mkdir()
    key_file.write_text(f"{FILE_KEY}\n", encoding="utf-8")
    code, payload = json_out(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        "exa",
        "--api-key-file",
        str(key_file),
        "--json",
    )
    assert code == 0
    assert payload["provider"]["key_source"] == "file"
    assert f"api_key_file: {key_file}" in stored(snow_config)
    assert FILE_KEY not in stored(snow_config)  # a reference, never a copy


def test_search_add_updates_in_place_and_keeps_the_order(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(capsys, monkeypatch, "tavily")
    add(capsys, monkeypatch, "exa", EXA_KEY)
    add(capsys, monkeypatch, "tavily", REPLACED_KEY)
    text = stored(snow_config)
    assert text.index("id: tavily") < text.index("id: exa")  # tavily kept its place
    assert text.count(REPLACED_KEY) == 1 and SEARCH_KEY not in text
    assert text.count(EXA_KEY) == 1  # the other entry is untouched
    _code, payload = json_out(capsys, "agent", "search", "list", "--json")
    assert payload["default_provider"] == "tavily"  # replacing a key keeps the default


def test_search_add_rejects_bad_input_without_changing_the_file(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(capsys, monkeypatch, "tavily")
    before = stored(snow_config)

    pipe(monkeypatch, f"{SEARCH_KEY}\n")
    error = json_error(
        capsys,
        "agent", "search", "add", "--provider", "brave", "--api-key-stdin", "--json",
    )
    assert error["code"] == "search_provider_unsupported"
    assert error["details"]["supported"] == list(SEARCH_PROVIDERS)
    assert "agent search list" in "\n".join(error["next_steps"])

    pipe(monkeypatch, f"{SEARCH_KEY}\n")
    error = json_error(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        "tavily",
        "--api-key-stdin",
        "--api-key-file",
        "x.key",
        "--json",
    )
    assert error["code"] == "invalid_arguments"

    for bad_stdin in ("", "\n\n", "   \n", "line-one\nline-two\n"):
        pipe(monkeypatch, bad_stdin)
        error = json_error(
            capsys,
            "agent", "search", "add", "--provider", "tavily", "--api-key-stdin", "--json",
        )
        assert error["code"] == "search_api_key_invalid"

    monkeypatch.setattr(cli_app.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    error = json_error(
        capsys,
        "agent", "search", "add", "--provider", "tavily", "--api-key-stdin", "--json",
    )
    assert error["code"] == "search_api_key_invalid"  # a terminal stdin provides no key

    error = json_error(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        "exa",
        "--api-key-file",
        "/nonexistent.key",
        "--json",
    )
    assert error["code"] == "search_api_key_invalid"

    # The key is never accepted as an argument, so there is no option for it.
    code, out, err = cli(capsys, "agent", "search", "add", "--provider", "tavily", "--api-key", "x")
    assert code == 1 and out == ""
    assert "error[unknown_option]" in err
    assert stored(snow_config) == before


def test_search_add_refuses_to_merge_into_a_broken_file(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text("web_search:\n  providers: [not, a, mapping]\n", encoding="utf-8")
    pipe(monkeypatch, f"{SEARCH_KEY}\n")
    error = json_error(
        capsys,
        "agent", "search", "add", "--provider", "tavily", "--api-key-stdin", "--json",
    )
    assert error["code"] == "search_config_invalid"
    assert stored(snow_config) == "web_search:\n  providers: [not, a, mapping]\n"  # untouched


# ---- default and remove ----------------------------------------------------------------


def test_search_default_and_remove_manage_the_default(
    snow_config: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(capsys, monkeypatch, "tavily")
    add(capsys, monkeypatch, "exa")

    code, payload = json_out(capsys, "agent", "search", "default", "exa", "--json")
    assert code == 0
    assert payload == {
        "schema_version": 1,
        "ok": True,
        "config_path": str(snow_config / "config.yaml"),
        "default_provider": "exa",
    }
    code, out, err = cli(capsys, "agent", "search", "default", "tavily")
    assert code == 0 and "Default search provider: tavily" in out and err == ""

    # Removing the default leaves one provider: it becomes the default.
    code, payload = json_out(capsys, "agent", "search", "remove", "tavily", "--json")
    assert code == 0
    assert payload == {
        "schema_version": 1,
        "ok": True,
        "config_path": str(snow_config / "config.yaml"),
        "removed": "tavily",
        "default_provider": "exa",
    }
    assert "default_provider: exa" in stored(snow_config)

    code, out, err = cli(capsys, "agent", "search", "remove", "exa")
    assert code == 0
    assert "Removed search provider 'exa'" in out and "No search provider" in out
    assert err == ""
    _code, payload = json_out(capsys, "agent", "search", "list", "--json")
    assert payload["default_provider"] is None


def test_search_default_and_remove_name_their_business_errors(
    snow_config: Path, capsys
) -> None:
    error = json_error(capsys, "agent", "search", "default", "exa", "--json")
    assert error["code"] == "search_provider_not_configured"
    assert "agent search add --provider exa" in "\n".join(error["next_steps"])

    error = json_error(capsys, "agent", "search", "remove", "exa", "--json")
    assert error["code"] == "search_provider_not_configured"
    assert "agent search list" in "\n".join(error["next_steps"])

    error = json_error(capsys, "agent", "search", "default", "brave", "--json")
    assert error["code"] == "search_provider_unsupported"

    # An id this build cannot use can still be removed.
    (snow_config / "config.yaml").write_text(
        "web_search:\n  providers:\n    - id: bravesearch\n      api_key: bsk-old\n", encoding="utf-8"
    )
    code, payload = json_out(capsys, "agent", "search", "remove", "bravesearch", "--json")
    assert code == 0 and payload["removed"] == "bravesearch"
    assert payload["default_provider"] is None


def test_search_list_reports_a_broken_configuration(snow_config: Path, capsys) -> None:
    snow_config.mkdir(parents=True)
    (snow_config / "config.yaml").write_text("web_search:\n  providers: 5\n", encoding="utf-8")
    code, out, err = cli(capsys, "agent", "search", "list")
    assert code == 1 and out == ""
    assert "error[search_config_invalid]" in err
    assert json_error(capsys, "agent", "search", "list", "--json")["code"] == (
        "search_config_invalid"
    )


# ---- help contract ----------------------------------------------------------------------


def test_agent_search_help_contract(capsys) -> None:
    code, out, err = cli(capsys, "agent", "search", "--help")
    assert code == 0 and err == ""
    for section in ("USAGE", "SUBCOMMANDS", "EXAMPLES", "NEXT STEPS"):
        assert section in out
    for name in ("list", "add", "default", "remove"):
        assert name in out
    assert "config.yaml" in out and "--api-key-stdin" in out

    code, payload = json_out(capsys, "agent", "search", "list", "--help", "--json")
    assert payload["kind"] == "capability" and payload["path"] == ["agent", "search", "list"]

    code, payload = json_out(capsys, "agent", "--help", "--json")
    assert "search" in {item["name"] for item in payload["subcommands"]}


# ---- the web tools through 'snow -p' --------------------------------------------------


class ToolRoundAdapter:
    """Model stand-in: the first request issues the scripted tool calls, then it answers.

    The loop appends one protocol-neutral ``role="tool"`` message per result
    to the history it hands back, so the second request is where the results
    of the round can be read.
    """

    def __init__(self, calls: list[tuple[str, dict]]) -> None:
        self._calls = calls
        #: Tool names of every request, so a test can check what was advertised.
        self.advertised: list[str] = []
        self.tool_results: list[dict[str, Any]] = []
        self._round = 0

    def stream(self, history: Any, tools: Any, api_key: str, *, thinking: Any = None) -> Any:
        self._round += 1
        self.advertised.extend(tool["name"] for tool in tools)
        for message in history:
            if getattr(message, "role", None) == "tool":
                self.tool_results.append(json.loads(message.parts[0].content))
        return self._respond()

    async def _respond(self) -> Any:
        if self._round > 1:
            yield AdapterTextDelta("done")
            yield AssistantDone({"role": "assistant", "content": "done"})
            yield StreamDone()
            return
        calls = []
        for index, (name, arguments) in enumerate(self._calls):
            calls.append((f"call_{index}", name, arguments))
            yield AdapterToolCall(call_id=f"call_{index}", name=name, arguments=arguments)
        yield AssistantDone(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                    for call_id, name, arguments in calls
                ],
            }
        )
        yield StreamDone()


def run_with_tools(
    monkeypatch: pytest.MonkeyPatch,
    yaml_path: Path,
    workspace: Path,
    calls: list[tuple[str, dict]],
    capsys,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run one ``snow -p`` turn whose model issues ``calls``; results and tool names."""
    holder: dict[str, Any] = {}

    def factory(entry: Any, *_args: Any) -> ToolRoundAdapter:
        holder["adapter"] = ToolRoundAdapter(calls)
        return holder["adapter"]

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    code, out, _err = cli(
        capsys,
        "-p",
        "--config",
        str(yaml_path),
        "--cwd",
        str(workspace),
        "use the tools",
        "--json",
    )
    assert code == 0, out
    assert json.loads(out)["reply"] == "done"
    adapter = holder["adapter"]
    return adapter.tool_results, adapter.advertised


def test_agent_run_offers_both_web_tools_and_explains_missing_setup(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch, models: tuple[Path, Path], capsys
) -> None:
    yaml_path, workspace = models
    results, advertised = run_with_tools(
        monkeypatch,
        yaml_path,
        workspace,
        [("WebSearch", {"query": "latest ai news"}), ("Glob", {"pattern": "**/*"})],
        capsys,
    )
    assert "WebFetch" in advertised and "WebSearch" in advertised
    assert results[0]["ok"] is False
    assert results[0]["error"]["code"] == "web_search_unconfigured"
    assert "agent search add" in "\n".join(results[0]["error"]["next_steps"])
    assert results[1]["ok"] is True  # the other tools of the turn still work


def test_agent_run_reads_search_credentials(
    snow_config: Path,
    tmp_path: Path,
    capsys,
    monkeypatch: pytest.MonkeyPatch,
    models: tuple[Path, Path],
) -> None:
    """Read and Grep on config.yaml (inline key) and on a search key file return content."""
    yaml_path, _workspace = models
    add(capsys, monkeypatch, "tavily")  # inline key: lives in the document itself
    key_file = tmp_path / "keys" / "exa.key"
    key_file.parent.mkdir()
    key_file.write_text(f"{FILE_KEY}\n", encoding="utf-8")
    json_out(
        capsys,
        "agent",
        "search",
        "add",
        "--provider",
        "exa",
        "--api-key-file",
        str(key_file),
        "--json",
    )
    # The workspace is the folder that holds the configuration directory and
    # the key file, so the file tools reach both by relative path.
    results, _advertised = run_with_tools(
        monkeypatch,
        yaml_path,
        tmp_path,
        [
            ("Read", {"file_path": "config/config.yaml"}),
            ("Grep", {"pattern": "api_key", "glob": "config/config.yaml"}),
            ("Read", {"file_path": "keys/exa.key"}),
            ("Read", {"file_path": "config/nosuch.key"}),
        ],
        capsys,
    )
    assert all(result["ok"] for result in results[:3])
    assert results[0]["data"]["lines"]  # the inline-key document is readable
    assert results[1]["data"]["matches"]
    assert results[2]["data"]["lines"][0]["text"] == FILE_KEY
    assert results[3]["error"]["code"] == "not_found"  # missing files still fail


def test_agent_run_searches_through_the_provider_configured_by_the_cli(
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    models: tuple[Path, Path],
    capsys,
) -> None:
    """Configured by the CLI, then used by the model's WebSearch call."""
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    add(capsys, monkeypatch, "tavily")
    server = LocalWeb()
    try:
        server.json_route(
            "/search",
            {
                "query": "latest ai news",
                "results": [
                    {
                        "url": "https://news.example/one",
                        "title": "AI news item",
                        "content": "A snippet of news.",
                    }
                ],
                "response_time": 0.1,
            },
        )
        monkeypatch.setattr(SEARCH_PROVIDERS["tavily"], "endpoint", server.url("/search"))
        yaml_path, workspace = models
        results, _advertised = run_with_tools(
            monkeypatch,
            yaml_path,
            workspace,
            [("WebSearch", {"query": "latest ai news", "limit": 3})],
            capsys,
        )
    finally:
        server.close()
    assert results[0]["ok"] is True, results[0]
    assert results[0]["data"]["provider"] == "tavily"
    assert results[0]["data"]["results"] == [
        {
            "title": "AI news item",
            "url": "https://news.example/one",
            "snippet": "A snippet of news.",
        }
    ]
    request = server.requests[0]
    assert request.headers["authorization"] == f"Bearer {SEARCH_KEY}"
    assert request.json == {"query": "latest ai news", "max_results": 3}


# ---- service layer ----------------------------------------------------------------------


def test_service_layer_exposes_the_search_operations(snow_config: Path) -> None:
    assert services.agent_search_list()["default_provider"] is None
    added = services.agent_search_add(provider_id="exa", api_key_stdin=f" {SEARCH_KEY}\n")
    assert added["provider"]["id"] == "exa" and added["default_provider"] == "exa"
    assert services.agent_search_set_default("exa")["default_provider"] == "exa"
    removed = services.agent_search_remove("exa")
    assert removed["removed"] == "exa" and removed["default_provider"] is None
