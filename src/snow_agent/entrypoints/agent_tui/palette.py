"""Restrained, terminal-native color palette for the inline chat TUI.

All conversation styles avoid background fills so the chat blends seamlessly
into dark, transparent, or custom terminal backgrounds. Rich styles and the
Markdown theme are pure Rich (no Textual dependency); the Textual inline theme
is built lazily so ``transcript.py`` and headless callers keep Textual unloaded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.style import Style
from rich.theme import Theme

#: Single source of truth for the semantic color tokens (no background fills).
#: Tuned for crisp legibility on both dark and light terminal backgrounds.
SNOW_COLORS: dict[str, str] = {
    "brand": "#5B8DEF",
    "brand_sub": "#6D82A0",
    "accent": "#5B8DEF",
    "accent_soft": "#6E9AF8",
    "secondary": "#0EA5E9",
    "tool": "#647D9E",
    "note": "#748094",
    "thinking": "#748094",
    "thinking_icon": "#5B677B",
    "detail": "#647086",
    "divider": "#525E74",
    "border": "#4B566C",
    "quote": "#76849B",
    "success": "#6FB887",
    "warning": "#D49A45",
    "steer": "#C79850",
    "error": "#E06C75",
}


@dataclass
class TranscriptPalette:
    """Optional rich styles per block kind; ``None`` fields render plain."""

    banner: Style | None = None
    user: Style | None = None
    user_prefix: Style | None = None
    steer: Style | None = None
    steer_prefix: Style | None = None
    thinking: Style | None = None
    thinking_icon: Style | None = None
    text: Style | None = None
    tool: Style | None = None
    tool_running: Style | None = None
    tool_ok: Style | None = None
    tool_error: Style | None = None
    detail: Style | None = None
    note: Style | None = None
    success: Style | None = None
    warning: Style | None = None
    error: Style | None = None
    files: Style | None = None
    divider: Style | None = None
    border: Style | None = None


def default_transcript_palette() -> TranscriptPalette:
    """Build the default restrained, background-less transcript palette."""
    c = SNOW_COLORS
    return TranscriptPalette(
        banner=Style(color=c["note"]),
        user=Style(bold=True),
        user_prefix=Style(color=c["accent"], bold=True),
        steer=Style(color=c["steer"]),
        steer_prefix=Style(color=c["warning"], bold=True),
        thinking=Style(color=c["thinking"], italic=True),
        thinking_icon=Style(color=c["thinking_icon"]),
        text=None,
        tool=Style(color=c["tool"]),
        tool_running=Style(color=c["secondary"]),
        tool_ok=Style(color=c["success"]),
        tool_error=Style(color=c["error"]),
        detail=Style(color=c["detail"]),
        note=Style(color=c["note"]),
        success=Style(color=c["success"]),
        warning=Style(color=c["warning"]),
        error=Style(color=c["error"]),
        files=Style(color=c["success"]),
        divider=Style(color=c["divider"]),
        border=Style(color=c["border"]),
    )


#: Rich theme applied to Markdown rendering: left-aligned headings, no dark
#: background slabs on inline code or code blocks, cohesive muted chrome.
MARKDOWN_THEME = Theme(
    {
        "markdown.h1": f"bold {SNOW_COLORS['accent']}",
        "markdown.h1.border": "none",
        "markdown.h2": f"bold {SNOW_COLORS['accent_soft']}",
        "markdown.h3": "bold",
        "markdown.h4": f"bold {SNOW_COLORS['note']}",
        "markdown.h5": f"italic {SNOW_COLORS['note']}",
        "markdown.h6": f"italic {SNOW_COLORS['detail']}",
        "markdown.h7": f"italic {SNOW_COLORS['detail']}",
        "markdown.code": SNOW_COLORS["secondary"],
        "markdown.code_block": "none",
        "markdown.block_quote": SNOW_COLORS["quote"],
        "markdown.hr": SNOW_COLORS["border"],
        "markdown.item": "none",
        "markdown.item.bullet": SNOW_COLORS["divider"],
        "markdown.item.number": SNOW_COLORS["accent"],
        "markdown.list": SNOW_COLORS["note"],
        "markdown.paragraph": "none",
        "markdown.strong": "bold",
        "markdown.em": "italic",
        "markdown.emph": "italic",
        "markdown.s": f"strike {SNOW_COLORS['detail']}",
        "markdown.link": SNOW_COLORS["accent"],
        "markdown.link_url": f"underline {SNOW_COLORS['detail']}",
        "markdown.table.border": SNOW_COLORS["border"],
        "markdown.table.header": f"bold {SNOW_COLORS['accent_soft']}",
        "markdown.kbd": f"bold {SNOW_COLORS['warning']}",
        "markdown.text": "none",
    }
)


#: Name registered on the Textual App for the inline native-background theme.
SNOW_INLINE_THEME_NAME = "snow-inline"


def build_textual_inline_theme() -> Any:
    """Construct the Textual ``Theme`` matching ``SNOW_COLORS`` lazily."""
    from textual.theme import Theme as TextualTheme

    c = SNOW_COLORS
    return TextualTheme(
        name=SNOW_INLINE_THEME_NAME,
        primary=c["accent"],
        secondary=c["secondary"],
        accent=c["accent"],
        foreground="ansi_default",
        background="ansi_default",
        surface="ansi_default",
        panel="ansi_default",
        boost="ansi_default",
        success=c["success"],
        warning=c["warning"],
        error=c["error"],
        dark=True,
        ansi=True,
        variables={
            "ansi-background": "ansi_default",
            "ansi-foreground": "ansi_default",
            "border-blurred": c["border"],
            "block-cursor-foreground": "ansi_black",
            "block-cursor-background": c["accent"],
            "input-cursor-background": "ansi_default",
            "input-cursor-foreground": "ansi_default",
            "input-cursor-text-style": "reverse",
            "input-selection-background": "#28354A",
            "input-selection-foreground": "ansi_default",
            "screen-selection-background": "#28354A",
            "screen-selection-foreground": "ansi_default",
        },
    )
