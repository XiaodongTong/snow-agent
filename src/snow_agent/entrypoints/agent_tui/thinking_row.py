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

    @property
    def expanded(self) -> bool:
        return self.reel.expanded

    @property
    def text(self) -> str:
        return self.reel.text

    def lines(self, width: int) -> list[str]:
        """The marquee row, or the header over the open body. Blank text is no row."""
        if not self.reel.text.strip():
            return []
        if self.reel.expanded:
            body = self.reel.expanded_body(width)
            return [self.reel.header_text(), *body.split("\n")] if body else [
                self.reel.header_text()
            ]
        return [self.reel.collapsed_text(width)]

    def commit(self, width: int) -> str:
        """The scrollback text for this segment, collapsed or opened as shown."""
        lines = thinking_commit_lines(
            self.reel.text, width, expanded=self.reel.expanded
        )
        return "".join(line + "\n" for line in lines)

    def set_expanded(self, expanded: bool, width: int) -> None:
        """Show the full text, or the one line: the marquee stops on the newest cells."""
        self.reel.expanded = expanded
        if not expanded:
            self.reel.settle(width)
