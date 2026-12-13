"""Unit tests for tool-result serialization and the loop's paging exemption.

Covers ``result_json`` / ``serialized_bytes`` (the one serializer that
stores, measures and clips every tool result: non-ASCII kept as itself, lone
surrogates and non-serializable values falling back safely), the storage of
tool results in neutral history, the oversized non-workspace result that used
to be clipped wholesale, and ``bounded_tool_result``'s exemption for the
paging tools (Glob / Grep / Read / WebFetch keep their model text within a
page).
"""

from __future__ import annotations

import json
from typing import Any

from snow_agent.core.agent_tool_results import (
    PAGED_TOOLS,
    TOOL_RESULT_PAGE_BYTES,
    bounded_tool_result,
    result_json,
    serialized_bytes,
)
from snow_agent.core.agent_tool_text import MAX_TOOL_TEXT_BYTES, tool_result_text
from snow_agent.core.model_messages import ToolCall, neutral_tool_results
from snow_agent.core.web_fetch import MAX_FETCH_TEXT_BYTES

# ---- result_json / serialized_bytes ---------------------------------------------------


def test_result_json_keeps_cjk_unescaped() -> None:
    text = result_json({"title": "登录失败", "text": "重试"})
    assert text == '{"title": "登录失败", "text": "重试"}'
    assert "\\u" not in text
    # a CJK character counts its three UTF-8 bytes, not the six of an escape
    assert len("雪".encode()) == 3
    assert serialized_bytes("雪") == len('"雪"'.encode())
    assert serialized_bytes({"title": "雪"}) == len('{"title": "雪"}'.encode())


def test_result_json_still_escapes_control_characters() -> None:
    assert result_json('say "hi"') == '"say \\"hi\\""'
    assert result_json("a\nb\\c") == '"a\\nb\\\\c"'
    assert result_json({"a": "b\tc"}) == '{"a": "b\\tc"}'


def test_result_json_lone_surrogate_falls_back_to_escaped_form() -> None:
    """A lone surrogate is not UTF-8 text: the value comes back as its
    ``\\uXXXX`` escape and the result encodes cleanly."""
    text = result_json({"bad": "\ud800"})
    assert "\\ud800" in text
    text.encode("utf-8")
    assert serialized_bytes({"bad": "\ud800"}) == len(text.encode("utf-8"))


def test_result_json_non_serializable_falls_back_to_str() -> None:
    sentinel = object()
    assert result_json(sentinel) == str(sentinel)
    assert result_json({"a": sentinel}) == str({"a": sentinel})


# ---- stored content and model text of a non-workspace tool ----------------------------


def test_neutral_tool_results_store_cjk_as_text() -> None:
    """A tool outside the rendered ones stores its result as the unescaped
    JSON text the model receives; a rendered tool's model text is unaffected
    (it is rendered from the stored envelope either way)."""
    call = ToolCall(call_id="call_0", name="WebSearch", arguments={"query": "x"})
    result = {"ok": True, "data": {"title": "使用指南", "text": "按步骤重试"}}
    messages = neutral_tool_results([call], [result])
    content = messages[0].parts[0].content
    assert content == result_json(result)
    assert "使用指南" in content and "按步骤重试" in content
    assert "\\u" not in content
    assert tool_result_text("WebSearch", content) == content  # passed through as stored
    fetch_call = ToolCall(call_id="call_1", name="WebFetch", arguments={"url": "https://x"})
    fetched = {"ok": True, "data": {"url": "https://x", "title": "使用指南", "text": "按步骤重试"}}
    fetch_content = neutral_tool_results([fetch_call], [fetched])[0].parts[0].content
    assert fetch_content == result_json(fetched) and "\\u" not in fetch_content
    assert tool_result_text("WebFetch", fetch_content) == (
        "Fetched https://x (title: 使用指南)\n按步骤重试"
    )
    read_call = ToolCall(call_id="call_2", name="Read", arguments={"file_path": "a.md"})
    read_result = {"ok": True, "data": {"path": "a.md", "lines": [{"line": 1, "text": "正文"}]}}
    read_text = tool_result_text(
        "Read", neutral_tool_results([read_call], [read_result])[0].parts[0].content
    )
    assert "正文" in read_text and "1: 正文" in read_text


# ---- non-workspace results stay whole under the UTF-8 measurement ---------------------


def test_bounded_tool_result_keeps_cjk_non_workspace_result_whole() -> None:
    """A WebFetch-shaped result with 48 KiB of CJK text fits the loop bound
    once measured as UTF-8 text, so it is returned whole. Before, the escaped
    serialization doubled the CJK cost and the loop replaced the whole result
    with a clipped string."""
    data = {
        "url": "https://example.com/guide",
        "title": "使用指南",
        "content_type": "text/html",
        "text": "操作" * (48 * 1024 // 6),  # 48 KiB of CJK at 3 bytes per char
        "truncated": False,
    }
    envelope = {"ok": True, "data": data}
    assert len(json.dumps(envelope).encode()) > 64 * 1024  # the old measurement clipped it
    assert serialized_bytes(envelope) <= 64 * 1024
    bounded = bounded_tool_result(envelope, 64 * 1024)
    assert bounded is envelope
    assert "truncated" not in bounded
    assert isinstance(bounded["data"], dict)
    assert bounded["data"]["title"] == "使用指南"


def test_bounded_tool_result_keeps_a_full_escaped_page_whole() -> None:
    """Lines full of quotes are the heaviest a full page serializes to; the
    envelope still fits the loop bound, so the loop never swaps the page for
    a clipped JSON string and the model reads it as it was fetched."""
    line = '  {"key": "value"},\n'
    page = line * (MAX_FETCH_TEXT_BYTES // len(line))
    envelope = {
        "ok": True,
        "data": {
            "url": "https://example.com/data.json",
            "title": None,
            "content_type": "application/json",
            "text": page,
            "truncated": False,
        },
    }
    assert serialized_bytes(envelope) > MAX_FETCH_TEXT_BYTES + 10 * 1024  # a quarter over the text
    assert bounded_tool_result(envelope, 64 * 1024) is envelope
    model_text = tool_result_text("WebFetch", result_json(envelope))
    assert model_text == "Fetched https://example.com/data.json\n" + page
    assert len(model_text.encode("utf-8")) < MAX_TOOL_TEXT_BYTES


def test_bounded_tool_result_returns_whole_result_inside_limit() -> None:
    envelope = {"ok": True, "data": {"text": "雪" * 10}}
    assert bounded_tool_result(envelope, 64 * 1024) is envelope
    assert bounded_tool_result(envelope, 1) is not envelope  # below the limit it clips


# ---- paging tools are exempt from the loop's envelope bound ---------------------------


def _oversized(tool: str) -> dict[str, Any]:
    """An ok envelope far over any loop bound."""
    return {"ok": True, "data": {"tool": tool, "text": "雪" * 40 * 1024}}


def test_bounded_tool_result_spares_paging_tools() -> None:
    assert PAGED_TOOLS == {"Glob", "Grep", "Read", "WebFetch", "HistorySearch", "HistoryRead"}
    for name in sorted(PAGED_TOOLS):
        result = _oversized(name)
        assert serialized_bytes(result) > TOOL_RESULT_PAGE_BYTES
        assert bounded_tool_result(result, 1024, tool=name) is result


def test_escape_dense_fetch_page_stays_a_page_not_a_clipped_json_string() -> None:
    """Tabs and newlines double when a page is stored, so a full TSV page
    serializes far over the loop bound. WebFetch sizes its page as the model
    receives it, so the loop leaves the envelope alone: the model reads the
    page as text and still sees where it was saved and where to continue."""
    envelope = {
        "ok": True,
        "data": {
            "url": "https://example.test/data.tsv",
            "title": None,
            "content_type": "text/plain",
            "text": "1\t2\t3\n" * (MAX_FETCH_TEXT_BYTES // 6),
            "truncated": True,
            "saved_path": "/state/web-fetch/20261213T000000Z-0123abcd.txt",
            "next": MAX_FETCH_TEXT_BYTES // 6 + 1,
        },
    }
    assert serialized_bytes(envelope) > 64 * 1024
    assert bounded_tool_result(envelope, 64 * 1024, tool="WebFetch") is envelope
    model_text = tool_result_text("WebFetch", result_json(envelope))
    assert model_text.startswith("Fetched https://example.test/data.tsv\n1\t2\t3\n")
    assert model_text.endswith(" Continue reading with the Read tool at offset: 8193]")
    assert len(model_text.encode("utf-8")) <= MAX_TOOL_TEXT_BYTES


def test_bounded_tool_result_bounds_other_tools() -> None:
    for name in ("Bash", "Write", "Edit", None):
        result = _oversized("Bash")
        bounded = bounded_tool_result(result, 1024, tool=name)
        assert bounded is not result
        assert bounded["truncated"] is True
        assert serialized_bytes(bounded) <= 1024
    # a page-sized result stays under the hard model-text bound via the page
    # budget, never via a clipped string
    page = _oversized("Read")
    assert serialized_bytes(page) > MAX_TOOL_TEXT_BYTES
    assert bounded_tool_result(page, 1024, tool="Read") is page
