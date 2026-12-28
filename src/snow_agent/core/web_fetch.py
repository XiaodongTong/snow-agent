"""WebFetch: read one http(s) URL as text the model can use.

``fetch_url`` validates the URL (http and https only), follows redirects hop
by hop up to :data:`MAX_REDIRECTS`, reads the body within a byte budget and
turns it into text: HTML pages are converted (title, headings, lists, tables
and links) and other text types - plain text, JSON, XML, source code - are
returned as they are. Binary content is refused rather than returned as
gibberish.

Every failure is an explicit :class:`FetchFailure` with a code: ``http_error``
carries the status, ``invalid_url``, ``binary_content``,
``too_many_redirects``, ``timeout`` and ``unreachable`` name the cause.
Nothing comes back as silently empty content, and only size limits truncate:
a page longer than the text budget is saved whole to a file and the result
carries its first whole lines, the path of that file and the line to
continue at, which is exactly where the Read tool picks the page up again.

The HTML conversion is a best-effort readability pass over the standard
library parser. It drops scripts, styles, navigation and other page chrome,
prefers the ``main`` / ``article`` region when it holds the bulk of the page,
and falls back to the whole document when that region is too small to be the
content.
"""

from __future__ import annotations

import codecs
import contextlib
import re
import tempfile
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from secrets import token_hex
from typing import Any
from urllib.parse import urljoin, urlsplit

from . import platform_fs as fs
from .web_http import AbortScope, WebHttpError, WebResponse, fetch

#: Redirect hops WebFetch follows before failing with ``too_many_redirects``.
MAX_REDIRECTS = 5
#: Longest URL accepted, in characters.
MAX_URL_CHARS = 2048
#: Decompressed body bytes one WebFetch reads before it stops and truncates.
MAX_FETCH_BYTES = 2 * 1024 * 1024
#: Returned text budget in UTF-8 bytes: a longer page is saved whole and cut
#: to the whole lines that fit.
MAX_FETCH_TEXT_BYTES = 48 * 1024
#: Directory, inside the state directory, that holds the pages saved whole.
SAVED_DIR_NAME = "web-fetch"
#: Total seconds one WebFetch call may spend across all its redirect hops.
FETCH_TOTAL_TIMEOUT = 60.0

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_FETCH_HEADERS = {
    "Accept": "text/html, application/xhtml+xml, text/*;q=0.9, application/json;"
    "q=0.8, application/xml;q=0.8, */*;q=0.5",
    "Accept-Encoding": "gzip, deflate",
}
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
#: Application-level media types that are plain text.
_TEXT_APPLICATION_TYPES = frozenset(
    {
        "application/javascript",
        "application/ecmascript",
        "application/x-javascript",
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/sql",
        "application/graphql",
        "application/x-sh",
        "application/sh",
        "application/x-httpd-php",
    }
)
#: Media types served for arbitrary bytes, where the content is sniffed instead.
_OPAQUE_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})

_HTML_HINT_RE = re.compile(rb"<\s*(html|!doctype|head|body|title|main|article|p|div)\b", re.I)
_META_CHARSET_RE = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.I)
#: File signatures at offset 0 of formats that are never text.
_BINARY_MAGIC = (
    b"%PDF",
    b"\x1f\x8b",
    b"PK\x03\x04",
    b"7z\xbc\xaf",
    b"Rar!",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"GIF8",
    b"BM",
    b"\x00\x00\x01\x00",
    b"\x7fELF",
    b"MZ",
    b"OggS",
    b"ID3",
    b"wOFF",
    b"\x00asm",
    b"SQLite format 3",
    b"\xfd7zXZ\x00",
    b"BZh",
)
_WS_RE = re.compile(r"\s+")

#: Tags whose whole subtree is never content.
_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "math",
        "iframe",
        "canvas",
        "object",
        "embed",
        "link",
        "meta",
    }
)
#: Page chrome: navigation, footers and forms. Dropped by the first pass only;
#: the fallback pass keeps them when the strict pass finds too little text.
_CHROME_TAGS = frozenset({"nav", "aside", "footer", "form", "button", "dialog", "menu"})
#: ARIA landmark roles that mark the same chrome on plain containers such as
#: ``<div role="navigation">``, the way most generated pages label it.
_CHROME_ROLES = frozenset(
    {
        "navigation",
        "banner",
        "contentinfo",
        "search",
        "complementary",
        "menubar",
        "menu",
        "form",
        "dialog",
    }
)
#: Boundaries that separate paragraphs (a blank line between blocks).
_PARAGRAPH_TAGS = frozenset(
    {
        "p",
        "table",
        "ul",
        "ol",
        "pre",
        "blockquote",
        "section",
        "article",
        "main",
        "header",
        "figure",
        "figcaption",
        "dt",
        "dd",
        "details",
        "summary",
        "fieldset",
    }
)
#: Boundaries that only end the current line.
_LINE_TAGS = frozenset({"div", "li", "tr", "caption", "option", "legend", "center"})
#: The region that usually holds the page's content.
_MAIN_TAGS = frozenset({"main", "article"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class FetchFailure(Exception):
    """One explicit WebFetch failure: a stable code plus a model-readable message."""

    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def validate_url(url: str) -> str:
    """Return the URL without its fragment, or raise ``invalid_url``."""
    if not isinstance(url, str) or not url.strip():
        raise FetchFailure("invalid_url", "The URL is empty.")
    url = url.strip()
    if len(url) > MAX_URL_CHARS:
        raise FetchFailure("invalid_url", f"The URL is longer than {MAX_URL_CHARS} characters.")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        raise FetchFailure("invalid_url", "The URL contains whitespace or control characters.")
    try:
        parts = urlsplit(url)
        port = parts.port  # reading it rejects a malformed port
    except ValueError as err:
        raise FetchFailure("invalid_url", f"The URL is malformed: {err}") from err
    del port
    if parts.scheme.lower() not in ("http", "https"):
        raise FetchFailure(
            "invalid_url",
            f"Unsupported URL scheme {parts.scheme or '(none)'!r}: WebFetch reads"
            " http:// and https:// URLs only.",
        )
    if not parts.hostname:
        raise FetchFailure("invalid_url", "The URL has no host, e.g. https://example.com/docs.")
    if parts.username is not None or parts.password is not None:
        raise FetchFailure(
            "invalid_url", "The URL embeds credentials; WebFetch does not request such URLs."
        )
    return url.split("#", 1)[0]


def fetch_url(
    url: str, *, scope: AbortScope, save_dir: Path | None = None
) -> dict[str, Any]:
    """Fetch ``url`` and return ``{url, title, content_type, text, truncated, note?}``.

    A page longer than :data:`MAX_FETCH_TEXT_BYTES` is saved whole as a new
    file under ``save_dir`` and ``text`` holds its first whole lines; the
    result then also carries ``saved_path`` and, when lines follow the page,
    ``next`` (the 1-based line Read continues at). Without ``save_dir``, or
    when the file cannot be written, the page is only cut and ``note`` says so.

    Raises :class:`FetchFailure` for every failure and
    :class:`~snow_agent.core.web_http.WebAborted` when the user stops.
    """
    target = validate_url(url)
    deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
    for _hop in range(MAX_REDIRECTS + 1):
        scope.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchFailure("timeout", f"WebFetch exceeded its {FETCH_TOTAL_TIMEOUT:g}s budget.")
        try:
            response = fetch(
                target,
                scope=scope,
                headers=dict(_FETCH_HEADERS),
                max_bytes=MAX_FETCH_BYTES,
                total_timeout=remaining,
            )
        except WebHttpError as err:
            raise FetchFailure(err.category, err.message) from err
        if response.status in _REDIRECT_STATUSES:
            location = response.headers.get("location", "")
            if not location:
                raise FetchFailure(
                    "http_error",
                    f"The server returned HTTP {response.status} without a redirect target.",
                    response.status,
                )
            target = validate_url(urljoin(target, location))
            continue
        return _read(response, target, save_dir, scope)
    raise FetchFailure(
        "too_many_redirects",
        f"The URL redirected more than {MAX_REDIRECTS} times; the last target was"
        f" {target}.",
    )


# ---- content handling ----------------------------------------------------------


def _read(
    response: WebResponse, url: str, save_dir: Path | None, scope: AbortScope
) -> dict[str, Any]:
    """Turn a 2xx response into the result; every other status is an error."""
    if not 200 <= response.status < 300:
        raise FetchFailure(
            "http_error",
            f"The server returned HTTP {response.status} for {url}.",
            response.status,
        )
    if response.status in (204, 205) or not response.body:
        return {
            "url": url,
            "title": None,
            "content_type": response.content_type,
            "text": "",
            "truncated": False,
            "note": f"The server returned no content (HTTP {response.status}).",
        }
    media = response.content_type
    if media is None or media in _OPAQUE_TYPES:
        media = _sniff(response.body[:8192])
    if media is None:
        raise FetchFailure(
            "binary_content",
            "The URL returned binary content"
            + (f" ({response.content_type})" if response.content_type else "")
            + "; WebFetch reads text only. Use Bash with curl to download it.",
        )
    if media in _HTML_TYPES:
        title, text = html_to_text(_decode(response.body, response.charset, html=True), url)
    elif (
        media.startswith("text/")
        or media in _TEXT_APPLICATION_TYPES
        or media.endswith(("+json", "+xml", "+yaml"))
    ):
        title, text = None, _decode(response.body, response.charset)
    else:
        raise FetchFailure(
            "binary_content",
            f"The URL returned {media}, which is not text; WebFetch reads text only."
            " Use Bash with curl to download it.",
        )
    data: dict[str, Any] = {
        "url": url,
        "title": title,
        "content_type": media,
        "text": text,
        "truncated": bool(response.truncated),
    }
    notes: list[str] = []
    if response.truncated:
        notes.append(
            f"The page is larger than the {MAX_FETCH_BYTES // (1024 * 1024)} MiB fetch"
            " limit; only its first part was read."
        )
    if len(text.encode("utf-8")) > MAX_FETCH_TEXT_BYTES:
        stripped = text.rstrip()
        if len(stripped.encode("utf-8")) <= MAX_FETCH_TEXT_BYTES:
            data["text"] = stripped  # only trailing whitespace crossed the limit
        else:
            data["text"], following, line_cut = _first_page(text, MAX_FETCH_TEXT_BYTES)
            data["truncated"] = True
            saved = _save(text, save_dir, scope) if save_dir is not None else None
            if saved is None:
                notes.insert(
                    0, f"Content truncated at the {MAX_FETCH_TEXT_BYTES // 1024} KiB text limit."
                )
            else:
                data["saved_path"] = saved
                if following is not None:
                    data["next"] = following
                if line_cut:
                    notes.insert(
                        0,
                        "The page stops inside line 1, which is longer than the text"
                        " limit; the rest of that line is in the saved file.",
                    )
    if notes:
        data["note"] = " ".join(notes)
    return data


def _sniff(head: bytes) -> str | None:
    """The media type of an unlabelled body: ``text/html``, ``text/plain`` or binary."""
    if head.startswith(_BINARY_MAGIC) or b"\x00" in head:
        return None
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if _HTML_HINT_RE.search(head[:1024]):
        return "text/html"
    return "text/plain"


def _decode(body: bytes, charset: str | None, *, html: bool = False) -> str:
    """Decode ``body`` with the declared charset (HTML may declare it in a meta tag)."""
    if html and charset is None:
        match = _META_CHARSET_RE.search(body[:4096])
        if match is not None:
            charset = match.group(1).decode("ascii", "replace")
    encoding = "utf-8"
    if charset:
        with contextlib.suppress(LookupError):
            codecs.lookup(charset)
            encoding = charset
    return body.decode(encoding, errors="replace").lstrip("\ufeff")


def _first_page(text: str, budget: int) -> tuple[str, int | None, bool]:
    """Cut an oversized ``text`` to its first page: ``(page, next, line_cut)``.

    The page is the longest prefix that ends at a newline and fits ``budget``
    UTF-8 bytes, so ``next`` - the 1-based number of the first line the page
    leaves out - is where the Read tool continues in the file the text was
    saved to. When not even the first line fits, the page is the start of
    that line cut on a character boundary: ``line_cut`` is set and ``next``
    is the line after it, or ``None`` when the long line is the only one.
    """
    start = count = used = 0
    while True:
        end = text.find("\n", start)
        if end < 0:
            break
        width = len(text[start:end].encode("utf-8")) + 1
        if used + width > budget:
            break
        used += width
        count += 1
        start = end + 1
    if count == 0:
        return _clip(text, budget), (2 if "\n" in text else None), True
    return text[:start], count + 1, False


def _save(text: str, directory: Path, scope: AbortScope) -> str | None:
    """Write ``text`` to a new file under ``directory`` and return its path.

    ``None`` when the file cannot be written: the page then comes back cut
    without a saved copy instead of the fetch failing.
    """
    scope.check()
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{token_hex(16)}.txt"
    temporary: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", dir=directory, suffix=".part", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)  # newlines stay as read, so the lines are Read's
        scope.check()
        # Publish only complete pages, never overwrite a concurrent fetch.
        fs.atomic_link_or_replace(temporary, directory / name)
    except OSError:
        return None
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
    return str(directory / name)


def _clip(text: str, budget: int) -> str:
    """``text`` cut to at most ``budget`` UTF-8 bytes on a character boundary."""
    if len(text.encode("utf-8")) <= budget:
        return text
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out).rstrip()


# ---- HTML to text --------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """Turns HTML into Markdown-like lines: ``# headings``, ``- items``, links.

    Text accumulates into a line buffer; every block boundary flushes it as
    one line. Paragraph boundaries ask for one blank line before the next
    line, list items and table rows do not, and a blank line is only ever
    inserted between two non-empty lines. A list marker or heading prefix
    waits until real text arrives, so an item that only wraps a block never
    leaves a bare ``-``. Everything inside a dropped subtree is ignored; a
    container is dropped when its tag says chrome or when its ARIA role does
    (``role="navigation"``). Lines found in the content region (``main``,
    ``article`` or ``role="main"``) are collected separately so the caller
    can prefer it.
    """

    def __init__(self, base_url: str, *, drop_chrome: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self._dropped: frozenset[str] = (
            _SKIP_TAGS | _CHROME_TAGS if drop_chrome else _SKIP_TAGS
        )
        self._chrome_roles = _CHROME_ROLES if drop_chrome else frozenset()
        self._all: list[tuple[str, bool]] = []
        self._main: list[tuple[str, bool]] = []
        self._targets = [self._all]
        self._open_dropped: list[str] = []
        self._pre = 0
        #: Tag names of the open content-region elements (``<main>``,
        #: ``<article>``, ``role="main"``); a same-name child counts too, so
        #: its closing tag does not close the region.
        self._main_stack: list[str] = []
        self._buf: list[str] = []
        self._buf_pre = False
        self._prefix = ""
        self._need_gap = False
        #: Open lists as ``[kind, last item number, an item has started]``.
        self._lists: list[list[Any]] = []
        self._table_rows = 0
        self._link: tuple[int, str] | None = None
        self._title: list[str] | None = None
        self.title: str | None = None

    # ---- parser events -------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._open_dropped:
            # A same-name child of a dropped container (a div inside a
            # dropped div) must not end the drop when it closes.
            if tag == self._open_dropped[-1] and tag not in _VOID_TAGS:
                self._open_dropped.append(tag)
            return
        if tag == "base":  # a base inside a dropped subtree is not the page's
            href = _attr(attrs, "href")
            if href:
                self._base = urljoin(self._base, href)
            return
        role = (_attr(attrs, "role") or "").strip().lower()
        if tag in self._dropped or role in self._chrome_roles:
            if tag not in _VOID_TAGS:
                self._open_dropped.append(tag)
            return
        enters_region = tag in _MAIN_TAGS or role == "main"
        if (enters_region or tag == (self._main_stack or [None])[-1]) and tag not in _VOID_TAGS:
            # Entering a content region, or a same-name child of one (a div
            # inside <div role="main">) whose closing tag must not end it.
            self._main_stack.append(tag)
            self._targets = [self._all, self._main]
        if tag == "title":
            self._flush(True)
            self._title = []
        elif tag == "br":
            if "".join(self._buf).strip():
                self._flush(False)
            else:
                self._need_gap = True  # a second <br> in a row asks for a blank line
        elif tag == "hr":
            self._put("---")
            self._flush(True)
        elif tag in _HEADING_TAGS:
            self._open(True)
            self._prefix = "#" * int(tag[1]) + " "
        elif tag == "li":
            # Items follow each other without blank lines, but the first item
            # keeps the paragraph gap before its list.
            self._open(False, tight=bool(self._lists and self._lists[-1][2]))
            self._prefix = self._item_marker()
        elif tag in ("td", "th"):
            if "".join(self._buf).strip():
                self._buf.append(" | ")
        elif tag in ("ul", "ol"):
            # A nested list continues its item, so it starts without a gap.
            self._open(True, tight=bool(self._lists))
            self._lists.append([tag, _int_attr(attrs, "start", 1) - 1, False])
        elif tag == "a":
            href = _attr(attrs, "href")
            if self._link is None and href and self._pre == 0:
                self._link = (len(self._buf), href)
        elif tag == "pre":
            self._open(True)
            self._pre += 1
        elif tag == "table":
            self._table_rows = 0
            self._open(True)
        elif tag in _PARAGRAPH_TAGS:
            self._open(True)
        elif tag == "tr":
            self._open(False, tight=self._table_rows > 0)
            self._table_rows += 1
        elif tag in _LINE_TAGS:
            self._open(False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A self-closing tag opens no subtree: void tags keep their effects,
        # block tags act as their own boundary.
        if tag in _VOID_TAGS:
            self.handle_starttag(tag, attrs)
        elif not self._open_dropped and tag in _PARAGRAPH_TAGS:
            self._flush(True)
        elif not self._open_dropped and tag in _LINE_TAGS:
            self._flush(False)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            if self._title is not None:
                self.title = "".join(self._title).strip() or None
                self._title = None
            return
        if tag in self._open_dropped:
            # Pop to the matching open tag, so an unclosed dropped tag cannot
            # swallow more than the HTML parser itself pairs with it.
            while self._open_dropped:
                if self._open_dropped.pop() == tag:
                    break
            return
        if self._open_dropped or tag in self._dropped or tag in _VOID_TAGS:
            return
        leaves_region = bool(self._main_stack) and tag == self._main_stack[-1]
        if tag == "a" and self._link is not None:
            self._close_link()
        elif tag == "pre" and self._pre:
            self._pre -= 1
            self._flush(True)
        elif tag in ("ul", "ol") and self._lists:
            self._flush(True)
            self._lists.pop()
        elif tag in _HEADING_TAGS:
            self._flush(True)
        elif tag in _PARAGRAPH_TAGS:
            self._flush(True)
        elif tag == "li":
            self._flush(False, tight=True)
        elif tag in _LINE_TAGS:
            self._flush(False, tight=tag == "tr")
        if leaves_region:
            self._main_stack.pop()  # after the flush, so the last line stays in the region
            if not self._main_stack:
                self._targets = [self._all]

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title.append(data)
            return
        if self._open_dropped or not data:
            return
        if self._pre:
            self._buf_pre = True
            self._put(data)  # pre text keeps its whitespace
            return
        text = _WS_RE.sub(" ", data)
        if not self._buf or self._buf[-1].endswith(" "):
            text = text.lstrip(" ")
        if text:
            self._put(text)

    # ---- text assembly -------------------------------------------------------

    def _put(self, text: str) -> None:
        """Append text to the line, after the pending heading / item prefix."""
        if self._prefix:
            self._buf.append(self._prefix)
            self._prefix = ""
        self._buf.append(text)

    def _item_marker(self) -> str:
        """The current item's line start: indentation by list nesting, then its marker."""
        indent = "  " * max(len(self._lists) - 1, 0)
        current = self._lists[-1] if self._lists else ["ul", 0, False]
        current[2] = True
        if current[0] == "ol":
            current[1] += 1
            return f"{indent}{current[1]}. "
        return f"{indent}- "

    def _close_link(self) -> None:
        start, href = self._link
        self._link = None
        text = "".join(self._buf[start:])
        del self._buf[start:]
        target = _link_target(self._base, href)
        label = text.strip()
        if target and label and label != target and len(label) <= 200:
            self._put(f"[{text}]({target})")
        else:
            self._put(text)

    def _open(self, gap: bool, *, tight: bool = False) -> None:
        """End the current line at an opening block tag, keeping a pending prefix.

        An item or heading that wraps another block keeps its marker for that
        block's text (``<li><p>text</p></li>`` stays ``- text``). An opening
        tag that finds no text pending leaves the spacing alone: the boundary
        before it already decided it.
        """
        self._flush(gap, opening=True, tight=tight)

    def _flush(self, gap: bool, *, opening: bool = False, tight: bool = False) -> None:
        """End the current line; ``gap`` asks for a blank line before the next.

        ``tight`` drops that request: list items and table rows follow each
        other without blank lines.
        """
        text = "".join(self._buf)
        pre = self._buf_pre
        self._buf = []
        self._buf_pre = False
        if not opening:
            self._prefix = ""  # a block that closed without text drops its marker
        self._link = None  # a link spanning a block boundary stays plain text
        if text.strip():
            # Leading space is a deliberate item indentation; never strip it.
            line = (text if pre else text.rstrip(), pre)
            for lines in self._targets:
                if self._need_gap and lines and lines[-1][0] != "":
                    lines.append(("", False))
                lines.append(line)
            self._need_gap = gap
        elif not opening:
            self._need_gap = self._need_gap or gap
        if tight:
            self._need_gap = False

    def result(self) -> tuple[str | None, str]:
        """``(title, text)``: the main region when it holds the content, else the page."""
        self._flush(True)
        page = _render(self._all)
        region = _render(self._main)
        if region and (len(region) >= 200 or len(region) * 2 >= len(page)):
            page = region
        return self.title, page


def _attr(attrs: list[tuple[str, str | None]], name: str) -> str | None:
    for key, value in attrs:
        if key == name and value:
            return value
    return None


def _int_attr(attrs: list[tuple[str, str | None]], name: str, default: int) -> int:
    raw = _attr(attrs, name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def _link_target(base: str, href: str) -> str | None:
    """The absolute http(s) URL a link points at, or ``None`` when it is not fetchable."""
    if href.strip().startswith("#"):
        return None
    try:
        return validate_url(urljoin(base, href.strip()))
    except FetchFailure:
        return None


def _render(lines: list[tuple[str, bool]]) -> str:
    """Join the collected lines, dropping blank runs at the start and the end."""
    out: list[str] = []
    for text, _pre in lines:
        if not text and (not out or out[-1] == ""):
            continue
        out.append(text)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def html_to_text(html: str, base_url: str) -> tuple[str | None, str]:
    """Convert an HTML document to ``(title, text)``.

    A first pass drops the page chrome (navigation, footers and forms, by tag
    or by ARIA role) and prefers the ``main`` / ``article`` / ``role="main"``
    region. A page that really is that short keeps its result; only when the
    pass reads
    almost nothing at all - a page whose content sits inside what looked like
    chrome - does a second pass keep those subtrees (still without scripts
    and styles), and it is used only when it reads more.
    """
    strict = _TextExtractor(base_url, drop_chrome=True)
    strict.feed(html)
    strict.close()
    title, text = strict.result()
    if len(text.strip()) < 20:
        relaxed = _TextExtractor(base_url, drop_chrome=False)
        relaxed.feed(html)
        relaxed.close()
        fallback_title, fallback = relaxed.result()
        if len(fallback.strip()) > len(text.strip()):
            return fallback_title or title, fallback
    return title, text


__all__ = [
    "FETCH_TOTAL_TIMEOUT",
    "FetchFailure",
    "MAX_FETCH_BYTES",
    "MAX_FETCH_TEXT_BYTES",
    "MAX_REDIRECTS",
    "MAX_URL_CHARS",
    "SAVED_DIR_NAME",
    "fetch_url",
    "html_to_text",
    "validate_url",
]
