"""One thinking segment on the page: a single line until ctrl+o opens it.

ctrl+o (tool detail) opens the full text of every row on the page and folds
them back on the next press. The row stays where the segment happened; it is
not a bottom dock and it is not a key binding of its own. The page draws the
row's styled lines and commits the exact same styling into scrollback.
"""

from __future__ import annotations

from io import StringIO
from typing import Any

from rich.console import Console
from rich.style import Style
from rich.text import Text

from .thinking_reel import (
    ThinkingReel,
    render_thinking_rich_lines,
    style_thinking_collapsed,
    style_thinking_window,
    thinking_commit_lines,
)


class ThinkingRow:
    """The text of one thinking segment and its two shapes: a line, or the body."""

    thinking = True

    def __init__(self, expanded: bool = False, palette: Any = None) -> None:
        self.reel = ThinkingReel()
        self.reel.expanded = expanded
        self._palette = palette
        #: The separator blank this segment prints ahead of its text, like any
        #: other block's chunk. Decided when the row enters the page.
        self.lead = False
        self._omitted_lead = False
        self._omitted_lines: list[str] = []

    @property
    def expanded(self) -> bool:
        return self.reel.expanded

    @property
    def text(self) -> str:
        return self.reel.text

    @property
    def full_text(self) -> str:
        if not self._omitted_lines:
            return self.reel.text
        prefix = "\n".join(self._omitted_lines)
        return f"{prefix}\n{self.reel.text}" if self.reel.text else prefix

    @property
    def expandable(self) -> bool:
        return bool(self.full_text.strip())

    @property
    def has_omitted(self) -> bool:
        return self._omitted_lead or bool(self._omitted_lines)

    def expanded_rich_lines(self, width: int) -> list[Text]:
        """Full expanded styled rows without mutating live-page state."""
        text = self.full_text
        if not text.strip():
            return []
        lines = thinking_commit_lines(text, max(1, width - 1), expanded=True)
        if not lines:
            return []
        icon_style, text_style = self._styles()
        styled = render_thinking_rich_lines(
            lines, expanded=True, icon_style=icon_style, text_style=text_style
        )
        return [Text(""), *styled] if (self.lead or self._omitted_lead) else styled

    def _styles(self) -> tuple[Style | None, Style | None]:
        palette = self._palette
        if palette is None:
            return None, None
        text_style = getattr(palette, "thinking", None)
        icon_style = getattr(palette, "thinking_icon", None) or text_style
        return icon_style, text_style

    def _raw_rows(self, width: int) -> list[str]:
        if not self.reel.text.strip():
            return []
        if self.reel.expanded:
            body = self.reel.expanded_body(max(1, width - 1))
            return (
                [self.reel.header_text(), *body.split("\n")]
                if body
                else [self.reel.header_text()]
            )
        return [self.reel.collapsed_text(width)]

    def lines(self, width: int) -> list[str]:
        """The separator blank when set, then the row(s) shown. Blank text is no row."""
        rows = self._raw_rows(width)
        if not rows:
            return []
        return ["", *rows] if self.lead else rows

    def rich_lines(self, width: int) -> list[Text]:
        """Styled rows matching ``lines(width)`` 1-to-1 for the live page."""
        rows = self._raw_rows(width)
        if not rows:
            return []
        icon_style, text_style = self._styles()
        if self.reel.expanded:
            styled = render_thinking_rich_lines(
                rows, expanded=True, icon_style=icon_style, text_style=text_style
            )
        else:
            styled = [self._collapsed_rich(width, icon_style, text_style)]
        return [Text(""), *styled] if self.lead else styled

    def _collapsed_rich(
        self, width: int, icon_style: Style | None, text_style: Style | None
    ) -> Text:
        """The collapsed row: the header, then the text window fading at its edges."""
        body = self.reel.body_width(width)
        if body <= 0:
            return style_thinking_collapsed(
                self.reel.collapsed_text(width), icon_style=icon_style, text_style=text_style
            )
        return style_thinking_window(
            self.reel.view_runs(body), icon_style=icon_style, text_style=text_style
        )

    def commit(self, width: int) -> str:
        """The scrollback text for this segment, collapsed or opened as shown."""
        lines = thinking_commit_lines(
            self.reel.text, width, expanded=self.reel.expanded
        )
        if not lines:
            return ""
        if self._palette is None:
            text = "".join(line + "\n" for line in lines)
            return ("\n" + text) if self.lead else text
        icon_style, text_style = self._styles()
        styled = render_thinking_rich_lines(
            lines,
            expanded=self.reel.expanded,
            icon_style=icon_style,
            text_style=text_style,
        )
        console = Console(
            file=StringIO(),
            width=max(1, width),
            height=1,
            force_terminal=True,
            color_system="truecolor",
        )
        if self.lead:
            console.file.write("\n")
        for row in styled:
            console.print(row, end="\n", overflow="ignore", crop=False)
        return console.file.getvalue()

    def omit_leading_lines(self, count: int) -> bool:
        """Drop leading rows the terminal already scrolled off. Keep the block."""
        if count <= 0:
            return not bool(self.text.strip())
        if self.lead and count > 0:
            self.lead = False
            self._omitted_lead = True
            count -= 1
        if count <= 0:
            return not bool(self.text.strip())
        if not self.expanded:
            # The collapsed row is the part still on screen.
            return not bool(self.text.strip())
        lines = self.reel.text.split("\n")
        if count >= len(lines):
            self._omitted_lines.extend(lines)
            self.reel.text = ""
            return True
        self._omitted_lines.extend(lines[:count])
        self.reel.text = "\n".join(lines[count:])
        return not bool(self.reel.text.strip())

    def restore_full(self) -> None:
        """Restore any lines omitted during a resize reflow."""
        if self._omitted_lines:
            prefix = "\n".join(self._omitted_lines)
            self.reel.text = f"{prefix}\n{self.reel.text}" if self.reel.text else prefix
            self._omitted_lines.clear()
        if self._omitted_lead:
            self.lead = True
            self._omitted_lead = False

    def set_expanded(self, expanded: bool, width: int) -> None:
        """Show the full text, or the one line: either way nothing is left to animate."""
        del width
        self.reel.expanded = expanded
        self.reel.settle()
