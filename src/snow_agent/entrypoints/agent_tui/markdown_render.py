"""Lightweight Markdown and transparent-background code highlighting.

Replaces Rich's heavyweight defaults (centered/boxed H1, dark-background
``monokai`` code blocks, magenta ``▌`` blockquotes, black-backed inline code)
with restrained typography that blends into the user's native terminal
background. Pure Rich: no Textual dependency.
"""

from __future__ import annotations

from typing import ClassVar

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import (
    BlockQuote,
    CodeBlock,
    Heading,
    HorizontalRule,
    Markdown,
)
from rich.rule import Rule
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Span, Text

from .palette import SNOW_COLORS

#: Code syntax theme paired with stripped backgrounds for transparent terminals.
CODE_SYNTAX_THEME = "one-dark"

#: Default border style for code blocks and quotes when styled.
DEFAULT_BORDER_STYLE = Style(color=SNOW_COLORS["border"])


def page_width(width: int) -> int:
    """Columns a row of the live page may fill: the terminal's last column stays free.

    The live renderer crops a row that reaches the last column, so a block is
    rendered to this width once. The page shows its rows as they are, and the
    scrollback and the saved transcript keep the same rows.
    """
    return max(1, width - 1)


def wrap_styled_cells(text: Text, width: int) -> list[Text]:
    """Fold styled ``Text`` into rows of at most ``width`` cells, keeping spans.

    Character boundaries match :func:`thinking_reel.wrap_cells` exactly so line
    counts for layout budgeting and terminal-resize folding always agree.
    """
    width = max(1, width)
    plain = text.plain
    if plain == "":
        return [Text("")]
    rows: list[Text] = []
    start = 0
    used = 0
    for idx, char in enumerate(plain):
        wide = max(1, cell_len(char))
        if used and used + wide > width:
            rows.append(text[start:idx])
            start = idx
            used = 0
        used += wide
    rows.append(text[start:])
    return rows


def _drop_bg(style: Style | str) -> Style | str:
    if isinstance(style, str):
        parsed = Style.parse(style)
        if parsed.bgcolor is None:
            return style
        return Style(
            color=parsed.color,
            bold=parsed.bold,
            dim=parsed.dim,
            italic=parsed.italic,
            underline=parsed.underline,
            strike=parsed.strike,
        )
    if style.bgcolor is None:
        return style
    return Style(
        color=style.color,
        bold=style.bold,
        dim=style.dim,
        italic=style.italic,
        underline=style.underline,
        strike=style.strike,
    )


def _strip_bgcolor(text: Text) -> Text:
    """Remove all background colors from ``text`` while keeping foreground styles."""
    cleaned = Text(text.plain, style=_drop_bg(text.style) if text.style else "")
    cleaned.spans = [
        Span(span.start, span.end, _drop_bg(span.style)) for span in text.spans
    ]
    return cleaned


def highlight_code_lines(
    lines: list[str],
    lexer_name: str,
    *,
    start_index: int = 0,
    styled: bool = True,
) -> list[Text]:
    """Syntax-highlight ``lines`` with transparent background and slice from ``start_index``.

    Passing preceding lines from the same code block preserves multi-line
    string and comment state during incremental streaming.
    """
    if not lines or start_index >= len(lines):
        return []
    if not styled:
        return [Text(line) for line in lines[start_index:]]
    lang = (lexer_name or "text").strip().partition(" ")[0] or "text"
    syntax = Syntax("", lang, theme=CODE_SYNTAX_THEME, background_color="default")
    highlighted = _strip_bgcolor(syntax.highlight("\n".join(lines)))
    split_lines = list(highlighted.split("\n", include_separator=False))
    # Syntax.highlight appends a trailing newline; keep exactly len(lines) rows.
    if len(split_lines) > len(lines):
        split_lines = split_lines[: len(lines)]
    while len(split_lines) < len(lines):
        split_lines.append(Text(""))
    return split_lines[start_index:]


def _clip_label_text(label: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if cell_len(label) <= limit:
        return label
    used = 0
    out: list[str] = []
    for char in label:
        wide = cell_len(char)
        if used + wide > limit:
            break
        out.append(char)
        used += wide
    return "".join(out)


def format_code_lines(
    highlighted: list[Text],
    width: int,
    *,
    border_style: Style | None,
    label: str | None = None,
    open_cap: bool = False,
    close_cap: bool = False,
) -> list[Text]:
    """Frame highlighted code rows with a thin left border and optional caps."""
    width = max(1, width)
    body_width = max(1, width - 2)
    rows: list[Text] = []
    if open_cap:
        cap = Text()
        cap.append("╭─", style=border_style or "")
        clean_label = (label or "").strip().partition(" ")[0]
        if clean_label and width > 3:
            clipped = _clip_label_text(clean_label, width - 3)
            if clipped:
                cap.append(" " + clipped, style=border_style or "")
        rows.append(cap)
    for line in highlighted:
        trimmed = line.copy()
        trimmed.rstrip()
        if trimmed.plain == "":
            rows.append(Text("│", style=border_style or ""))
            continue
        for wrapped in wrap_styled_cells(trimmed, body_width):
            row = Text()
            row.append("│ ", style=border_style or "")
            row.append(wrapped)
            rows.append(row)
    if close_cap:
        rows.append(Text("╰─", style=border_style or ""))
    return rows


class _LeftHeading(Heading):
    """All heading levels left-aligned, concise weight and color, no full-width box."""

    LEVEL_ALIGN: ClassVar[dict[str, str]] = {
        "h1": "left",
        "h2": "left",
        "h3": "left",
        "h4": "left",
        "h5": "left",
        "h6": "left",
    }

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        text = self.text.copy()
        text.justify = "default"
        yield text


class _LightCodeBlock(CodeBlock):
    """Transparent-background code block with language cap and thin left border."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        code = str(self.text).rstrip("\n")
        if not code:
            return
        styled = console.color_system is not None
        border_style = console.get_style("markdown.hr", default=DEFAULT_BORDER_STYLE) if styled else None
        raw_lines = code.splitlines()
        highlighted = highlight_code_lines(raw_lines, self.lexer_name, styled=styled)
        label = "" if self.lexer_name in ("", "text", "default") else self.lexer_name
        rows = format_code_lines(
            highlighted,
            options.max_width,
            border_style=border_style,
            label=label,
            open_cap=True,
            close_cap=True,
        )
        for row in rows:
            yield row


class _LightBlockQuote(BlockQuote):
    """Blockquote framed with a thin muted vertical rule instead of magenta ``▌``."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        render_options = options.update(width=max(1, options.max_width - 2))
        lines = console.render_lines(self.elements, render_options, style=self.style)
        styled = console.color_system is not None
        bar_style = console.get_style("markdown.hr", default=DEFAULT_BORDER_STYLE) if styled else Style()
        new_line = Segment("\n")
        padding = Segment("│ ", bar_style)
        for line in lines:
            yield padding
            yield from line
            yield new_line


class _LightHorizontalRule(HorizontalRule):
    """Thin muted horizontal divider."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        style = console.get_style("markdown.hr", default="none")
        yield Rule(style=style, characters="─")
        yield Text()


class SnowMarkdown(Markdown):
    """Markdown renderer tailored for Snow's native-background inline chat."""

    elements = {
        **Markdown.elements,
        "heading_open": _LeftHeading,
        "fence": _LightCodeBlock,
        "code_block": _LightCodeBlock,
        "blockquote_open": _LightBlockQuote,
        "hr": _LightHorizontalRule,
    }
