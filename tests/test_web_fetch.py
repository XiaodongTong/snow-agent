"""WebFetch: URL validation, HTML conversion and the real transport loop.

The transport cases run the real ``httpx2`` stack against the loopback
server in ``tests/_web_harness.py``; timeouts use shortened budgets so the
suite stays fast. Nothing contacts the network.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from _web_harness import LocalWeb
from snow_agent.core import agent_web_tools, web_fetch, web_http
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_web_tools import WebTools
from snow_agent.core.web_fetch import (
    MAX_FETCH_TEXT_BYTES,
    FetchFailure,
    html_to_text,
    validate_url,
)
from snow_agent.core.web_http import AbortScope

_PAGE = (
    b"<html><head><title>Docs &amp; Guide</title><script>var x='<p>no</p>';</script>"
    b"<style>p{}</style></head><body><nav><a href='/home'>Home</a></nav>"
    b"<main><h1>Hello</h1><p>Body text with a <a href='/next'>link</a> and"
    b" <a href='other/page.html'>a relative one</a>.</p></main>"
    b"<footer>(c) nobody</footer></body></html>"
)
_PAGE_TEXT = (
    "# Hello\n\nBody text with a [link]({base}/next) and"
    " [a relative one]({base}/other/page.html)."
)


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the agent away from the real configuration directory and proxies."""
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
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


@pytest.fixture
def web() -> LocalWeb:
    server = LocalWeb()
    yield server
    server.close()


def fetch(url: str) -> dict:
    return WebTools().execute("WebFetch", {"url": url})


# ---- HTML conversion ---------------------------------------------------------------


def test_html_to_text_keeps_title_headings_lists_tables_and_links() -> None:
    html = """<html><head><title>Quickstart &#183; Docs</title></head><body>
    <h2>Install</h2>
    <p>Run <code>pip install x</code> and read <a href="/cfg#keys">the config docs</a>.</p>
    <ul><li><p>First item</p></li><li>Second <b>bold</b> item</li></ul>
    <ol start="3"><li>third</li><li>fourth</li></ol>
    <table><tr><th>Name</th><th>Value</th></tr><tr><td>a</td><td>b</td></tr></table>
    <ul><li>a<ul><li>a1</li></ul></li></ul>
    <p>plain <a href="https://example.com/x">https://example.com/x</a></p>
    <p>anchor <a href="#top">top</a>, script <a href="javascript:alert(1)">bad</a>,
    mail <a href="mailto:a@b.c">mail</a></p>
    </body></html>"""
    title, text = html_to_text(html, "https://example.com/docs/start")
    assert title == "Quickstart · Docs"
    assert text == "\n".join(
        [
            "## Install",
            "",
            "Run pip install x and read [the config docs](https://example.com/cfg).",
            "",
            "- First item",
            "- Second bold item",
            "",
            "3. third",
            "4. fourth",
            "",
            "Name | Value",
            "a | b",
            "",
            "- a",
            "  - a1",
            "",
            "plain https://example.com/x",
            "",
            "anchor top, script bad, mail mail",
        ]
    )


def test_html_to_text_drops_scripts_styles_and_page_chrome() -> None:
    html = (
        "<nav>menu item</nav><aside>sidebar text</aside>"
        "<main><p>The real content of the page.</p></main>"
        "<footer>copyright</footer><form><input name='q'><button>Go</button></form>"
        "<noscript>enable js</noscript><template><p>templated</p></template>"
    )
    _title, text = html_to_text(html, "https://example.com/")
    assert text == "The real content of the page."


def test_html_to_text_prefers_main_region_and_falls_back_when_it_is_small() -> None:
    body = "<p>" + "body word " * 40 + "</p>"
    _title, text = html_to_text(f"<main>{body}</main><div>outside</div>", "https://e.x/")
    assert "body word" in text and "outside" not in text

    # A main region too small to be the content does not hide the page.
    _title, text = html_to_text(
        "<main><p>tiny</p></main><div>" + "rest " * 300 + "</div>", "https://e.x/"
    )
    assert "rest" in text


def test_html_to_text_reads_aria_landmarks() -> None:
    """Chrome and content marked by ARIA roles on plain containers.

    Generated pages label navigation and content with ``role`` on ``<div>``
    instead of ``<nav>`` / ``<main>``; a same-name ``<div>`` inside the
    content region must not end it when it closes.
    """
    html = (
        '<div role="navigation"><a href="/">Home</a></div>'
        '<header role="banner">site banner</header>'
        '<div role="main"><div class="section"><p>First part.</p>'
        '<div class="note">a nested same-name div</div><p>Second part.</p></div></div>'
        '<aside role="complementary">related links</aside>'
        '<div role="contentinfo">footer text</div>'
    )
    assert html_to_text(html, "https://e.x/") == (
        None,
        "First part.\n\na nested same-name div\nSecond part.",
    )


def test_html_to_text_pairs_dropped_and_region_containers_by_tag() -> None:
    """Nesting is counted per tag name, so an inner close never ends the outer."""
    html = (
        "<nav><div><a href='/a'>A</a></div>still navigation</nav>"
        "<main><article><p>Article body.</p></article><p>After the article.</p></main>"
        "<div role=\"main\"><div><p>Region one.</p></div><div><p>Region two.</p></div></div>"
    )
    _title, text = html_to_text(html, "https://e.x/")
    assert text == "Article body.\n\nAfter the article.\n\nRegion one.\n\nRegion two."


def test_html_to_text_recovers_content_hidden_in_chrome() -> None:
    """A page whose text sits inside what looked like chrome is read anyway."""
    html = "<html><body><nav>" + "<p>navigation-looking paragraph</p>" * 40 + "</nav></body></html>"
    title, text = html_to_text(html, "https://e.x/")
    assert title is None
    assert "navigation-looking paragraph" in text


def test_html_to_text_keeps_preformatted_whitespace_and_line_breaks() -> None:
    _title, text = html_to_text(
        "<pre><code>def f():\n    return 1  &lt;  2</code></pre><p>a<br>b<br><br>c</p>",
        "https://e.x/",
    )
    assert text == "def f():\n    return 1  <  2\n\na\nb\n\nc"


# ---- URL validation ----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/hosts",
        "ftp://example.com/x",
        "javascript:alert(1)",
        "http://",
        "http://user:pass@example.com/",
        "   ",
        "http://exa mple.com/",
        "http://example.com:" + "9" * 10,
        "http://" + "a" * 3000 + ".com/",
    ],
)
def test_validate_url_rejects_non_http_and_malformed_urls(url: str) -> None:
    with pytest.raises(FetchFailure) as caught:
        validate_url(url)
    assert caught.value.code == "invalid_url"


def test_validate_url_normalises_scheme_and_drops_the_fragment() -> None:
    assert validate_url("HTTPS://Example.com/a#section") == "HTTPS://Example.com/a"


# ---- transport against the loopback server -----------------------------------------


def test_fetch_reads_html_with_title_and_absolute_links(web: LocalWeb) -> None:
    web.add("/page", body=_PAGE, ctype="text/html; charset=utf-8")
    result = fetch(web.url("/page"))
    assert result["ok"] is True, result
    assert result["data"] == {
        "url": web.url("/page"),
        "title": "Docs & Guide",
        "content_type": "text/html",
        "text": _PAGE_TEXT.format(base=web.base),
        "truncated": False,
    }
    request = web.seen("/page")[0]
    assert request.headers["user-agent"].startswith("snow-agent/")
    assert "text/html" in request.headers["accept"]


def test_fetch_decompresses_gzip_and_reads_meta_charset(web: LocalWeb) -> None:
    web.add("/gz", body=b"<html><title>Gz</title><body><p>compressed</p></body></html>", gzip=True)
    assert fetch(web.url("/gz"))["data"]["text"] == "compressed"

    web.add(
        "/gbk",
        body="<html><head><meta charset='gbk'></head><body><p>中文内容</p></body></html>".encode(
            "gbk"
        ),
        ctype="text/html",
    )
    assert fetch(web.url("/gbk"))["data"]["text"] == "中文内容"


def test_fetch_returns_plain_text_and_json_as_they_are(web: LocalWeb) -> None:
    web.add("/text", body=b"line one\nline two\n", ctype="text/plain")
    data = fetch(web.url("/text"))["data"]
    assert (data["text"], data["title"], data["content_type"]) == (
        "line one\nline two\n",
        None,
        "text/plain",
    )

    payload = b'{"a": 1, "b": [true, null]}'
    web.add("/data.json", body=payload, ctype="application/json")
    data = fetch(web.url("/data.json"))["data"]
    assert data["text"] == payload.decode("utf-8")
    assert data["title"] is None

    web.add("/feed", body=b"<rss><item>x</item></rss>", ctype="application/rss+xml")
    assert fetch(web.url("/feed"))["data"]["text"] == "<rss><item>x</item></rss>"


def test_fetch_sniffs_unlabelled_bodies(web: LocalWeb) -> None:
    web.add("/raw.md", body=b"# looks like markdown\n", ctype="application/octet-stream")
    assert fetch(web.url("/raw.md"))["data"]["text"] == "# looks like markdown\n"

    web.add("/frag", body=b"<p>a fragment</p>", ctype=None)
    data = fetch(web.url("/frag"))["data"]
    assert data["content_type"] == "text/html" and data["text"] == "a fragment"


@pytest.mark.parametrize(
    ("ctype", "body"),
    [
        ("image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40),
        ("application/zip", b"PK\x03\x04" + b"0" * 40),
        ("application/pdf", b"%PDF-1.7 ..."),
        ("video/mp4", b"....ftyp"),
        ("application/octet-stream", b"\x00\x01\x02binary"),
        ("application/octet-stream", b"BM" + b"\x00" * 30),
        ("application/octet-stream", b"\xff\xfe\xfa not utf-8"),
    ],
)
def test_fetch_refuses_binary_content(web: LocalWeb, ctype: str, body: bytes) -> None:
    web.add("/bin", body=body, ctype=ctype)
    result = fetch(web.url("/bin"))
    assert result["ok"] is False
    assert result["error"]["code"] == "binary_content"
    assert "text" not in result["error"]


def test_fetch_reports_http_errors_with_the_status(web: LocalWeb) -> None:
    web.add("/missing", status=404, body=b"<p>gone</p>", ctype="text/html")
    result = fetch(web.url("/missing"))
    assert result["ok"] is False
    assert result["error"] == {
        "code": "http_error",
        "message": f"The server returned HTTP 404 for {web.url('/missing')}.",
        "status_code": 404,
    }

    web.add("/down", status=503, body=b"later", ctype="text/plain")
    assert fetch(web.url("/down"))["error"]["status_code"] == 503

    web.add("/nowhere", status=302, ctype="text/html")
    assert fetch(web.url("/nowhere"))["error"]["status_code"] == 302


def test_fetch_follows_redirects_and_reports_the_final_url(web: LocalWeb) -> None:
    web.add("/start", status=301, headers={"Location": "/middle"})
    web.add("/middle", status=302, headers={"Location": web.url("/page")})
    web.add("/page", body=_PAGE, ctype="text/html")
    data = fetch(web.url("/start"))["data"]
    assert data["url"] == web.url("/page")
    assert data["title"] == "Docs & Guide"


def test_fetch_fails_past_the_redirect_limit_or_into_another_scheme(web: LocalWeb) -> None:
    web.add("/loop", status=302, headers={"Location": "/loop"})
    result = fetch(web.url("/loop"))
    assert result["error"]["code"] == "too_many_redirects"
    assert "more than 5 times" in result["error"]["message"]
    assert len(web.seen("/loop")) == 6  # the first hop plus five redirects

    web.add("/to-file", status=302, headers={"Location": "file:///etc/passwd"})
    assert fetch(web.url("/to-file"))["error"]["code"] == "invalid_url"


# ---- oversized pages: saved whole, read continues where the page stopped ---------


def _numbered(count: int) -> bytes:
    """A plain-text body of ``count`` numbered lines, 62 bytes each with its newline."""
    return "".join(f"line {number:05d} " + "x" * 50 + "\n" for number in range(count)).encode()


def _read_from(saved: Path, following: int, workspace: Path) -> dict:
    """What the Read tool returns for ``saved`` from line ``following`` on."""
    workspace.mkdir(exist_ok=True)
    read = WorkspaceTools(workspace).execute("Read", {"file_path": str(saved), "offset": following})
    return read["data"]


def _lines_of(page: dict) -> str:
    return "".join(f"{item['text']}\n" for item in page["lines"])


def test_oversized_page_is_saved_whole_and_read_continues_where_it_stopped(
    web: LocalWeb, tmp_path: Path
) -> None:
    body = _numbered(1400)  # 84 KiB: a full page plus a remainder Read returns at once
    web.add("/long", body=body, ctype="text/plain")
    data = fetch(web.url("/long"))["data"]

    assert data["truncated"] is True
    page = data["text"]
    assert body.decode().startswith(page) and page.endswith("\n")
    assert len(page.encode("utf-8")) <= MAX_FETCH_TEXT_BYTES < len(body)
    assert "note" not in data
    # The whole text is in a new file inside the state directory.
    saved = Path(data["saved_path"])
    assert saved.is_absolute()
    assert saved.parent == Path(os.environ["SNOW_AGENT_CONFIG_DIR"]) / "web-fetch"
    assert saved.read_bytes() == body
    # ``next`` is the first line the page leaves out: Read carries on there.
    assert data["next"] == page.count("\n") + 1 == 793
    rest = _read_from(saved, data["next"], tmp_path / "workspace")
    assert page + _lines_of(rest) == body.decode()
    assert rest["total_lines"] == 1400


def test_crlf_page_counts_lines_the_way_read_does(web: LocalWeb, tmp_path: Path) -> None:
    body = _numbered(1400).replace(b"\n", b"\r\n")
    web.add("/crlf", body=body, ctype="text/plain")
    data = fetch(web.url("/crlf"))["data"]
    page = data["text"]
    saved = Path(data["saved_path"])
    assert saved.read_bytes() == body
    assert data["next"] == page.count("\n") + 1
    rest = _read_from(saved, data["next"], tmp_path / "workspace")
    assert page.replace("\r\n", "\n") + _lines_of(rest) == body.decode().replace("\r\n", "\n")


def test_converted_html_page_is_saved_as_its_text(web: LocalWeb) -> None:
    paragraph = "<p>" + "word " * 20 + "</p>"
    html = (
        "<html><head><title>Big</title></head><body><main>"
        + paragraph * 1000
        + "</main></body></html>"
    )
    web.add("/big.html", body=html.encode(), ctype="text/html")
    data = fetch(web.url("/big.html"))["data"]
    title, full = html_to_text(html, web.url("/big.html"))
    assert data["title"] == title == "Big"
    assert Path(data["saved_path"]).read_text(encoding="utf-8") == full
    assert full.startswith(data["text"]) and data["text"].endswith("\n")
    assert data["next"] == data["text"].count("\n") + 1


def test_page_of_one_long_line_is_saved_and_says_where_it_stopped(web: LocalWeb) -> None:
    """No whole line fits when the first one is longer than the text limit:
    the page is the start of that line, and nothing follows it to continue at."""
    body = b"x" * (MAX_FETCH_TEXT_BYTES * 2)
    web.add("/one-line", body=body, ctype="text/plain")
    data = fetch(web.url("/one-line"))["data"]
    assert data["truncated"] is True
    assert data["text"] == "x" * MAX_FETCH_TEXT_BYTES
    assert Path(data["saved_path"]).read_bytes() == body
    assert "next" not in data
    assert data["note"] == (
        "The page stops inside line 1, which is longer than the text limit;"
        " the rest of that line is in the saved file."
    )

    # Lines after the long first one continue at offset 2.
    web.add(
        "/first-long",
        body=b"y" * (MAX_FETCH_TEXT_BYTES + 10) + b"\nsecond\nthird\n",
        ctype="text/plain",
    )
    data = fetch(web.url("/first-long"))["data"]
    assert data["text"] == "y" * MAX_FETCH_TEXT_BYTES
    assert data["next"] == 2
    assert "stops inside line 1" in data["note"]


def test_trailing_whitespace_alone_does_not_cut_a_page(web: LocalWeb) -> None:
    body = b"z" * (MAX_FETCH_TEXT_BYTES - 4) + b"\n" * 8  # four bytes over, all of it blank
    web.add("/padding", body=body, ctype="text/plain")
    data = fetch(web.url("/padding"))["data"]
    assert (data["truncated"], data["text"]) == (False, "z" * (MAX_FETCH_TEXT_BYTES - 4))
    assert "saved_path" not in data and "note" not in data


def test_page_that_cannot_be_saved_is_only_cut_and_says_so(
    web: LocalWeb, tmp_path: Path
) -> None:
    """A state directory that cannot hold the file never fails the fetch."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    web.add("/long", body=_numbered(1400), ctype="text/plain")
    data = WebTools(blocker).execute("WebFetch", {"url": web.url("/long")})["data"]
    assert data["truncated"] is True
    assert data["text"].endswith("\n")
    assert len(data["text"].encode("utf-8")) <= MAX_FETCH_TEXT_BYTES
    assert "saved_path" not in data and "next" not in data
    assert data["note"] == "Content truncated at the 48 KiB text limit."


def test_page_cut_by_the_fetch_limit_is_saved_as_read_and_says_so(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the byte budget only part of the page is read; that part is what
    gets saved, and the result still says the page goes on."""
    monkeypatch.setattr(web_fetch, "MAX_FETCH_BYTES", 60 * 1024)
    body = _numbered(1400)  # 84 KiB: more than the 60 KiB now read
    web.add("/huge", body=body, ctype="text/plain")
    data = fetch(web.url("/huge"))["data"]
    assert data["truncated"] is True
    # The first 60 KiB were read: 990 whole lines and the start of the 991st.
    assert Path(data["saved_path"]).read_bytes() == body[: 60 * 1024]
    assert data["text"] == body[: 792 * 62].decode()  # the 792 whole lines of the first page
    assert data["next"] == 793
    assert "fetch limit" in data["note"]

    # Within the text budget, a body past the byte budget is only marked.
    monkeypatch.setattr(web_fetch, "MAX_FETCH_BYTES", 4096)
    web.add("/huge-one-line", body=b"y" * 100_000, ctype="text/plain")
    data = fetch(web.url("/huge-one-line"))["data"]
    assert data["truncated"] is True
    assert len(data["text"]) == 4096
    assert "fetch limit" in data["note"]
    assert "saved_path" not in data


def test_fetch_returns_no_content_statuses_as_marked_empty(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_fetch, "MAX_FETCH_BYTES", 4096)
    web.add("/none", status=204)
    data = fetch(web.url("/none"))["data"]
    assert data["text"] == "" and data["note"].endswith("(HTTP 204).")


def test_fetch_times_out_waiting_for_headers_or_on_a_trickle(
    web: LocalWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_http, "WEB_READ_TIMEOUT", 0.5)
    web.add("/late", body=b"too late", ctype="text/plain", delay=5.0)
    started = time.monotonic()
    result = fetch(web.url("/late"))
    assert time.monotonic() - started < 4.0
    assert result["error"]["code"] == "timeout"

    # A body that keeps trickling never hits the per-read timeout; the total
    # budget ends it and the outcome is still an explicit timeout.
    monkeypatch.setattr(web_http, "WEB_READ_TIMEOUT", 30.0)
    monkeypatch.setattr(web_fetch, "FETCH_TOTAL_TIMEOUT", 1.0)
    web.add("/trickle", body=b"z" * 1000, ctype="text/plain", drip=8.0)
    started = time.monotonic()
    result = fetch(web.url("/trickle"))
    assert time.monotonic() - started < 5.0
    assert result["error"]["code"] == "timeout"


def test_fetch_reports_an_unreachable_host(tmp_path: Path) -> None:
    closed = LocalWeb()
    url = closed.url("/")
    closed.close()  # the port is free again: nothing listens there
    result = fetch(url)
    assert result["error"]["code"] == "unreachable"


# ---- tool contract -----------------------------------------------------------------


def test_webfetch_schema_and_param_validation() -> None:
    tools = WebTools()
    schema = tools.schemas()[0]
    assert schema["name"] == "WebFetch"
    assert schema["parameters"]["required"] == ["url"]
    assert schema["parameters"]["additionalProperties"] is False

    for params in ({}, {"url": 5}, {"url": "  "}):
        assert tools.execute("WebFetch", params)["error"]["code"] == "invalid_params"
    assert tools.execute("WebFetch", "not-a-dict")["error"]["code"] == "invalid_params"
    assert tools.execute("WebNope", {"url": "http://x/"})["error"]["code"] == "unknown_tool"
    # a missing parameter is reported with the accepted ones, an undeclared
    # key never fails the call: it runs and the result says what was ignored
    missing = tools.execute("WebFetch", {"uri": "http://x/"})["error"]["message"]
    assert missing == (
        "Missing required parameter 'url'. Accepted parameters: url (required)."
    )
    refused = tools.execute("WebFetch", {"url": "ftp://x/", "extra": 1})
    assert refused["error"]["code"] == "invalid_url"
    assert refused["note"] == (
        "Ignored unexpected parameter(s) 'extra'. Accepted parameters: url (required)."
    )


# ---- stopping ----------------------------------------------------------------------


def _stop_mid_call(url: str, *, wait_for) -> dict:
    """Run one WebFetch on a thread, interrupt it once ``wait_for`` returns."""
    tools = WebTools()
    box: dict = {}

    def run() -> None:
        box["result"] = tools.execute("WebFetch", {"url": url})

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    wait_for()
    started = time.monotonic()
    tools.interrupt()
    worker.join(timeout=10.0)
    box["elapsed"] = time.monotonic() - started
    return box


def test_stop_cuts_off_a_fetch_waiting_for_headers(web: LocalWeb) -> None:
    web.add("/slow", body=b"late", ctype="text/plain", delay=20.0)
    box = _stop_mid_call(web.url("/slow"), wait_for=lambda: web.wait_hit("/slow"))
    assert box["elapsed"] < 2.0, box["elapsed"]
    assert box["result"]["error"]["code"] == "cancelled"


def test_stop_cuts_off_a_fetch_reading_a_trickling_body(web: LocalWeb) -> None:
    web.add("/trickle", body=b"z" * 400, ctype="text/plain", drip=60.0)
    box = _stop_mid_call(web.url("/trickle"), wait_for=lambda: web.wait_hit("/trickle"))
    assert box["elapsed"] < 2.0, box["elapsed"]
    assert box["result"]["error"]["code"] == "cancelled"


def test_scope_abort_is_idempotent_and_checks_fail_fast() -> None:
    scope = AbortScope()
    scope.check()  # not aborted: a no-op
    scope.abort()
    scope.abort()
    with pytest.raises(web_http.WebAborted):
        scope.check()


def test_an_abort_during_validation_prevents_fetch(web, monkeypatch) -> None:
    tools = WebTools()
    validate = agent_web_tools._validate_params

    def stop(schema, params):
        tools.interrupt()
        return validate(schema, params)

    monkeypatch.setattr(agent_web_tools, "_validate_params", stop)
    result = tools.execute("WebFetch", {"url": web.url("/unreachable")})
    assert result["error"]["code"] == "cancelled"
    assert web.requests == []
