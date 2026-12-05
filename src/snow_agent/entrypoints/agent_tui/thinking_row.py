"""One thinking segment on the page: a single line until ctrl+o opens it.

ctrl+o (tool detail) opens the full text of every row on the page and folds
them back on the next press. The row stays where the segment happened; it is
not a bottom dock and it is not a key binding of its own. The page draws the
row's lines; the row only keeps the text and the shape shown.
"""

from __future__ import annotations

from .thinking_reel import ThinkingReel, thinking_commit_lines


class ThinkingRow:
    """The text of one thinking segment and its two shapes: a line, or the body."""

    thinking = True

    def __init__(self, expanded: bool = False) -> None:
        self.reel = ThinkingReel()
        self.reel.expanded = expanded
        #: The separator blank this segment prints ahead of its text, like any
        #: other block's chunk. Decided when the row enters the page.
        self.lead = False

    @property
    def expanded(self) -> bool:
        return self.reel.expanded

    @property
    def text(self) -> str:
        return self.reel.text

    def lines(self, width: int) -> list[str]:
        """The separator blank when set, then the row(s) shown. Blank text is no row."""
        if not self.reel.text.strip():
            return []
        if self.reel.expanded:
            body = self.reel.expanded_body(width)
            rows = [self.reel.header_text(), *body.split("\n")] if body else [
                self.reel.header_text()
            ]
        else:
            rows = [self.reel.collapsed_text(width)]
        return ["", *rows] if self.lead else rows

    def commit(self, width: int) -> str:
        """The scrollback text for this segment, collapsed or opened as shown."""
        lines = thinking_commit_lines(
            self.reel.text, width, expanded=self.reel.expanded
        )
        text = "".join(line + "\n" for line in lines)
        return ("\n" + text) if self.lead and text else text

    def set_expanded(self, expanded: bool, width: int) -> None:
        """Show the full text, or the one line: the marquee stops on the newest cells."""
        self.reel.expanded = expanded
        if not expanded:
            self.reel.settle(width)
