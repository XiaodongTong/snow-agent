"""The web tools through real CLI processes.

Composes the real chain - ``python -m snow_agent agent run`` / ``agent chat``
as separate processes, the real loop and tool set, the real ``httpx2``
transport - against loopback stand-ins: a scripted OpenAI-protocol model
endpoint whose first turn calls WebFetch, and the page server from
``tests/_web_harness.py``. The PTY cases drive ``agent chat`` with terminal
bytes and assert on the raw output stream, which is what a terminal would
keep in its scrollback.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from _web_harness import LocalWeb
from test_agent_first_run_e2e import (
    LocalEndpoints,
    PtyCli,
    _chat_env,
    _key_caret,
    _press,
    _sse_delta,
)

pytestmark = pytest.mark.e2e

PAGE_TOKEN = "the-release-word-is-kestrel-71"
PAGE_HTML = (
    "<html><head><title>Release notes</title></head><body><main>"
    "<h1>Release notes</h1><p>Everything you need to know is that "
    f"{PAGE_TOKEN}.</p></main></body></html>"
)
TAVILY_KEY = "tvly-PTY-KEY-MARKER-fe3210"


def _env(config_dir: Path, endpoints: LocalEndpoints) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    env.update(_chat_env(config_dir, endpoints))
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


class FetchTurnEndpoints(LocalEndpoints):
    """Model stand-in: the first turn fetches one page, the second answers from it."""

    def __init__(self, page_url: str) -> None:
        super().__init__()
        self.page_url = page_url

    def chat_stream_chunks(self, body: dict[str, Any]) -> list[str]:
        if len(self.chat_requests) == 1:
            args = json.dumps({"url": self.page_url})
            return [
                _sse_delta(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-fetch-1",
                                "type": "function",
                                "function": {"name": "WebFetch", "arguments": args},
                            }
                        ]
                    }
                ),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        # Later turns answer with whatever the last tool returned, so the
        # reply can only be right if the page really was read.
        tool_content = next(
            (
                message.get("content")
                for message in reversed(body.get("messages", []))
                if message.get("role") == "tool"
            ),
            "",
        )
        # The page reaches the model as plain text behind its URL and title.
        if tool_content.startswith("Fetched "):
            answer = f"The page says: {tool_content}"
        else:
            answer = f"WebFetch failed: {tool_content}"
        return [
            _sse_delta({"content": answer}),
            _sse_delta({}, finish_reason="stop"),
            "data: [DONE]\n\n",
        ]


def test_agent_run_reads_a_page_and_answers_from_its_content(
    tmp_path: Path,
) -> None:
    """WebFetch returns the titled, readable page; the answer quotes its content."""
    pages = LocalWeb()
    pages.add("/release-notes", body=PAGE_HTML.encode("utf-8"), ctype="text/html")
    endpoints = FetchTurnEndpoints(pages.url("/release-notes"))
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "snow_agent",
                "agent",
                "run",
                "summarise the release notes page",
                "--json",
            ],
            env=_env(config_dir, endpoints),
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=90,
        )
    finally:
        endpoints.stop()
        pages.close()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["ok"] is True
    assert "(title: Release notes)" in payload["reply"]
    assert PAGE_TOKEN in payload["reply"]  # the answer is based on the page
    assert payload["files"] == []
    assert len(endpoints.chat_requests) == 2  # one fetch round, one answer round
    assert len(pages.seen("/release-notes")) == 1


def test_agent_run_reports_a_failed_fetch_to_the_model(
    tmp_path: Path,
) -> None:
    """An HTTP error comes back as an explicit status; it does not end the turn."""
    pages = LocalWeb()
    pages.add("/gone", status=404, body=b"gone", ctype="text/html")
    endpoints = FetchTurnEndpoints(pages.url("/gone"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        completed = subprocess.run(
            [
                sys.executable, "-m", "snow_agent", "agent", "run",
                "read the page", "--json",
            ],
            env=_env(tmp_path / "config", endpoints),
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=90,
        )
    finally:
        endpoints.stop()
        pages.close()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    reply = json.loads(completed.stdout)["reply"]
    assert "WebFetch failed" in reply and "HTTP 404" in reply


class SlowFetchEndpoints(LocalEndpoints):
    """Request two pages that cannot finish before the interrupt."""

    def __init__(self, page_url: str) -> None:
        super().__init__()
        self.page_url = page_url

    def chat_stream_chunks(self, body: dict[str, Any]) -> list[str]:
        def args(i):
            return json.dumps({"url": self.page_url + str(i)})

        return [
            _sse_delta(
                {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"call-slow-fetch-{i}",
                            "type": "function",
                            "function": {"name": "WebFetch", "arguments": args(i)},
                        }
                        for i in range(2)
                    ]
                }
            ),
            _sse_delta({}, finish_reason="tool_calls"),
            "data: [DONE]\n\n",
        ]


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_agent_run_ctrl_c_ends_a_slow_fetch_at_once(tmp_path: Path) -> None:
    """Ctrl+C while WebFetch waits on a slow page ends the CLI in seconds,
    long before the page would have answered."""
    pages = LocalWeb()
    for i in range(2):
        pages.add(f"/slow{i}", body=b"late", ctype="text/plain", delay=60.0)
    endpoints = SlowFetchEndpoints(pages.url("/slow"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "run", "read the slow page"],
        env=_env(tmp_path / "config", endpoints),
        cwd=workspace,
        foreground=True,  # the ctrl+c byte must reach the CLI as SIGINT
    )
    try:
        for i in range(2):
            pages.wait_hit(f"/slow{i}", timeout=12)
        assert cli.proc.poll() is None
        started = time.monotonic()
        _press(cli, "\x03", gap=0.1)
        exit_code = cli.wait_exit(timeout=10)
        elapsed = time.monotonic() - started
    finally:
        if cli.proc.poll() is None:
            cli.close()
        else:
            cli.close_master()
        endpoints.stop()
        pages.close()
    assert exit_code is not None, "agent run ignored ctrl+c"
    assert elapsed < 10.0, f"the stop took {elapsed:.1f}s; the page answers after 60s"
    assert exit_code == 1, f"agent run exited with {exit_code}"
    assert "turn_cancelled" in cli.screen_text()
    assert len(endpoints.chat_requests) == 1  # the cancelled turn made no second request


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_chat_search_picker_masks_keys_and_ctrl_c_backs_out_one_card_at_a_time(
    tmp_path: Path,
) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _env(config_dir, endpoints)
    env["SNOW_AGENT_CATALOG_URL"] = endpoints.catalog_url
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        cli.wait_for("/workspace")
        cli.send_and_wait("/connect", "❯ /connect")
        cli.send_and_wait("\r", "[LLM]")
        cli.send_and_wait("\x1b[C", "enter add or replace key")
        cli.send_and_wait("\x1b[B", "❯ Tavily")
        before = len(cli.raw_output())
        cli.send("\r")
        cli.wait_for_raw(_key_caret("A"), after=before)
        before = len(cli.raw_output())
        cli.send(f"\x1b[200~{TAVILY_KEY}\x1b[201~")
        cli.wait_for_raw(_key_caret(" ", prefix="•" * len(TAVILY_KEY)), after=before)
        before = len(cli.raw_output())
        cli.send("\x1b[D")
        cli.wait_for_raw(_key_caret("•", prefix="•" * (len(TAVILY_KEY) - 1)), after=before)
        cli.send("\r")
        cli.wait_for("Saved the Tavily search credential")

        cli.send_and_wait("/connect", "❯ /connect")
        cli.send_and_wait("\r", "[LLM]")
        cli.send_and_wait("\x1b[C", "Configured · Default")
        cli.send_and_wait("\x1b[B", "❯ Tavily")
        cli.send_and_wait("\r", "enter save")
        discarded = "discarded-pty-key"
        cli.send_and_wait(f"\x1b[200~{discarded}\x1b[201~", "•" * len(discarded))
        cli.send_and_wait("\x03\x03", "❯ Message Snow")
        assert "Press ctrl+c again to quit." not in cli.screen_text()
        stored = (config_dir / "search.yaml").read_text(encoding="utf-8")
        assert f"api_key: {TAVILY_KEY}" in stored
        assert "default_provider: tavily" in stored
        assert discarded not in stored

        cli.send_and_wait("/connect", "❯ /connect")
        cli.send_and_wait("\r", "[LLM]")
        cli.send_and_wait("\x1b[C", "[Web Search]")
        cli.send_and_wait("\x03", "❯ Message Snow")
        cli.send_and_wait("\x03", "Press ctrl+c again to quit.")
        assert cli.proc.poll() is None
        cli.send("\x03")
        exit_code = cli.wait_exit(timeout=10)
    finally:
        if cli.proc.poll() is None:
            cli.close()
        else:
            cli.close_master()
        endpoints.stop()
    assert exit_code == 0, f"the chat exited with {exit_code}"
    raw = cli.raw_output().decode("utf-8", "replace")
    assert TAVILY_KEY not in raw and discarded not in raw
