"""Full-session expandable detail viewer for thinking traces and tool calls.

Inline scrollback lines cannot be edited once they leave the live page, and
expanding a large activity group on the live page would evict it into
scrollback irreversibly. :class:`TranscriptDetailScreen` renders the session's
complete structured history (live turns and resumed ``ReplayTurn`` history
alike) in an inline scrollable card so ``ctrl+o`` can open and close every
collapsed thinking and tool group at any time.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Static

from ...core.agent_session_store import ReplayTurn
from .activity_group import ActivityGroup
from .inline_card import InlineCardScreen
from .presentation import SEPARATOR, muted
from .thinking_row import ThinkingRow
from .tool_detail import plural
from .transcript import TranscriptWriter
from .turn_tail import _Text

#: Throttle interval (seconds) for live updates while a turn streams in the background.
_LIVE_REFRESH_SECONDS = 0.08


def _zero_clock() -> float:
    return 0.0


class _HistoryCollector:
    """In-memory sink turning replayed ``TranscriptWriter`` events into live blocks."""

    def __init__(self, palette: Any) -> None:
        self._palette = palette
        self.blocks: list[Any] = []
        self._active_group: ActivityGroup | None = None
        self._open: ThinkingRow | None = None
        self._writer: TranscriptWriter | None = None

    def attach(self, writer: TranscriptWriter) -> None:
        self._writer = writer

    def settle_activity(self) -> None:
        group, self._active_group = self._active_group, None
        self._open = None
        if group is not None:
            group.settle()

    def emit(self, chunk: str) -> None:
        if not chunk.strip():
            return
        self.settle_activity()
        self.blocks.append(_Text(chunk if chunk.endswith("\n") else chunk + "\n"))

    def show_steer(self, message: str, _waiting: str) -> None:
        self.emit(message)

    def handle_thinking(self, kind: str, text: str) -> bool:
        if kind == "drop":
            self._open = None
            group = self._active_group
            if group is not None and group.drop_open_thinking():
                self._active_group = None
                if group in self.blocks:
                    self.blocks.remove(group)
            return False
        if kind == "close":
            row, self._open = self._open, None
            if self._active_group is not None:
                return self._active_group.close_thinking()
            if row is not None:
                row.reel.settle()
            return False
        if kind != "delta":
            return False
        if self._open is None:
            writer = self._writer
            lead = bool(writer is not None and writer.thinking_lead_blank())
            group = self._ensure_active_group(lead_blank=lead)
            self._open = group.ensure_open_thinking()
        self._open.reel.push(text)
        return False

    def handle_tool_activity(
        self, phase: str, call_id: str, closed: str, opened: str, meta: dict[str, Any]
    ) -> None:
        if phase == "start":
            group = self._ensure_active_group(lead_blank=closed.startswith("\n"))
            self._open = None
            group.start_tool(call_id, closed, opened, meta)
            return
        target: ActivityGroup | None = None
        if call_id:
            for block in reversed(self.blocks):
                if isinstance(block, ActivityGroup) and block.owns_call(call_id):
                    target = block
                    break
        if target is None:
            target = self._ensure_active_group(lead_blank=closed.startswith("\n"))
        self._open = None
        target.finish_tool(call_id, closed, opened, meta)

    def handle_tool_event(
        self, phase: str, call_id: str, closed: str, opened: str
    ) -> None:
        self.settle_activity()
        if phase == "start":
            self.blocks.append(_Text(closed, opened, call_id=call_id or None))
            return
        if call_id:
            for block in reversed(self.blocks):
                if getattr(block, "call_id", None) == call_id:
                    block.update(closed, opened)
                    block.call_id = None
                    return
        self.blocks.append(_Text(closed, opened))

    def _ensure_active_group(self, *, lead_blank: bool) -> ActivityGroup:
        if self._active_group is None:
            group = ActivityGroup(False, palette=self._palette, clock=_zero_clock)
            group.lead = lead_blank
            self._active_group = group
            self.blocks.append(group)
        return self._active_group


def build_history_blocks(
    turns: Iterable[ReplayTurn],
    *,
    width: int = 80,
    palette: Any = None,
) -> list[Any]:
    """Reconstruct structured expandable blocks from persisted ``ReplayTurn``s."""
    collector = _HistoryCollector(palette)
    writer = TranscriptWriter(collector.emit, width=max(1, width), palette=palette)
    collector.attach(writer)
    writer.visual_thinking = True
    writer.on_thinking = collector.handle_thinking
    writer.on_tool_activity = collector.handle_tool_activity
    writer.on_tool_event = collector.handle_tool_event
    writer.on_activity_settle = collector.settle_activity
    writer.on_steer_row = collector.show_steer
    for turn in turns:
        writer._replay_history_turn(turn)
    collector.settle_activity()
    return collector.blocks


def render_detail_document(
    blocks: Sequence[Any], *, width: int
) -> tuple[Text, list[int], int, int]:
    """Render every block in expanded shape at ``width``.

    Returns ``(document, group_offsets, expandable_count, tool_step_count)`` where
    ``group_offsets`` holds the 0-based line index of each expandable block's
    first non-blank row.
    """
    target_width = max(20, width)
    lines: list[Text] = []
    group_offsets: list[int] = []
    expandable_count = 0
    tool_step_count = 0

    for block in blocks:
        expanded_fn = getattr(block, "expanded_rich_lines", None)
        block_lines = expanded_fn(target_width) if callable(expanded_fn) else block.rich_lines(target_width)
        if not block_lines:
            continue
        is_expandable = bool(getattr(block, "expandable", False))
        if is_expandable:
            expandable_count += 1
            if isinstance(block, ActivityGroup):
                tool_step_count += block.tool_count
            elif isinstance(block, _Text):
                tool_step_count += 1
        recorded_offset = False
        for row in block_lines:
            if not lines and not row.plain.strip():
                continue
            if is_expandable and not recorded_offset and row.plain.strip():
                group_offsets.append(len(lines))
                recorded_offset = True
            lines.append(row)

    while lines and not lines[-1].plain.strip():
        lines.pop()

    if not lines:
        return muted("No thinking or tool activity in this session yet."), [], 0, 0

    doc = Text()
    for index, row in enumerate(lines):
        if index:
            doc.append("\n")
        doc.append_text(row)
    return doc, group_offsets, expandable_count, tool_step_count


class TranscriptDetailScreen(InlineCardScreen):
    """Scrollable inline card showing all expanded thinking and tool details."""

    BINDINGS = [
        Binding("ctrl+o", "close", "Close", priority=True),
        Binding("escape", "close", "Close"),
        Binding("q", "close", show=False),
        Binding("up", "scroll_up_line", show=False),
        Binding("k", "scroll_up_line", show=False),
        Binding("down", "scroll_down_line", show=False),
        Binding("j", "scroll_down_line", show=False),
        Binding("pageup", "page_up", show=False),
        Binding("ctrl+u", "page_up", show=False),
        Binding("b", "page_up", show=False),
        Binding("pagedown", "page_down", show=False),
        Binding("ctrl+d", "page_down", show=False),
        Binding("space", "page_down", show=False),
        Binding("home", "scroll_top", show=False),
        Binding("g", "scroll_top", show=False),
        Binding("end", "scroll_bottom", show=False),
        Binding("G", "scroll_bottom", show=False),
        Binding("left_square_bracket", "prev_group", show=False),
        Binding("right_square_bracket", "next_group", show=False),
    ]

    CSS = (
        InlineCardScreen.CSS
        + """
    #detail-card {
        width: 100%;
        max-width: 100%;
        height: auto;
        max-height: 100vh;
    }
    #detail-scroll {
        height: auto;
        max-height: 80vh;
        scrollbar-size: 0 0;
        background: transparent;
    }
    #detail-body {
        width: 1fr;
        height: auto;
        background: transparent;
    }
    """
    )

    def __init__(
        self,
        turn_tail: Any,
        cancel_exit_window: Callable[[], None],
        *,
        is_running: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(cancel_exit_window)
        self._turn_tail = turn_tail
        self._is_running = is_running
        self._group_offsets: list[int] = []
        self._total_lines = 0
        self._refresh_timer: Any = None
        self._positioned = False
        self._follow_tail = False

    def compose(self) -> ComposeResult:
        with Vertical(id="detail-card", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Transcript details", id="detail-title", classes="card-title", markup=False)
                yield Static("", id="detail-position", classes="card-count", markup=False)
            with VerticalScroll(id="detail-scroll"):
                yield Static("", id="detail-body", markup=False)
            yield Static("", id="detail-hint", classes="card-hint", markup=False)

    def on_mount(self) -> None:
        scroll = self.query_one("#detail-scroll", VerticalScroll)
        self.watch(scroll, "scroll_y", self._update_position)
        self.watch(scroll, "virtual_size", self._update_position)
        self._turn_tail.add_history_listener(self._on_history_change)
        self._render_content()
        self.call_after_refresh(self._initial_position)
        self.call_after_refresh(scroll.focus)

    def on_unmount(self) -> None:
        self._turn_tail.remove_history_listener(self._on_history_change)
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None

    def on_resize(self) -> None:
        self._render_content()
        self.call_after_refresh(self._update_position)

    def _update_preview(self) -> None:
        """Hook called by ``InlineResizeCoordinator`` after a settled terminal resize."""
        self._render_content()

    def _content_width(self) -> int:
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
            region_width = scroll.scrollable_content_region.width
            if region_width > 0:
                return max(20, region_width)
        except NoMatches:
            pass
        return max(20, int(self.size.width or 80) - 4)

    def _render_content(self) -> None:
        try:
            body = self.query_one("#detail-body", Static)
            title = self.query_one("#detail-title", Static)
            hint = self.query_one("#detail-hint", Static)
        except NoMatches:
            return
        doc, offsets, exp_count, step_count = render_detail_document(
            self._turn_tail.history_blocks,
            width=self._content_width(),
        )
        self._group_offsets = offsets
        self._total_lines = len(doc.plain.splitlines()) if doc.plain else 0
        body.update(doc)

        parts = ["Transcript details"]
        if step_count > 0:
            parts.append(plural(step_count, "step"))
        elif exp_count > 0:
            parts.append(plural(exp_count, "thinking block"))
        if self._is_running is not None and self._is_running():
            parts.append("running")
        title.update(SEPARATOR.join(parts))

        nav = (
            f"↑/↓ scroll{SEPARATOR}pgup/pgdn{SEPARATOR}[/] group{SEPARATOR}ctrl+o / esc close"
            if len(offsets) > 1
            else f"↑/↓ scroll{SEPARATOR}pgup/pgdn{SEPARATOR}ctrl+o / esc close"
        )
        hint.update(nav)
        self._update_position()

    def _initial_position(self) -> None:
        if self._positioned:
            return
        self._positioned = True
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
        except NoMatches:
            return
        visible = scroll.scrollable_content_region.height
        total = scroll.virtual_size.height or self._total_lines
        if visible <= 0 or total <= visible:
            self._follow_tail = True
            self._update_position()
            return
        if self._group_offsets:
            last_y = self._group_offsets[-1]
            if total - last_y <= visible:
                self._follow_tail = True
                scroll.scroll_end(animate=False, immediate=True)
            else:
                self._follow_tail = False
                scroll.scroll_to(y=max(0, last_y - 1), animate=False, immediate=True)
        else:
            self._follow_tail = True
            scroll.scroll_end(animate=False, immediate=True)
        self._update_position()

    def _on_history_change(self) -> None:
        if self._refresh_timer is not None:
            return
        self._refresh_timer = self.set_timer(_LIVE_REFRESH_SECONDS, self._flush_live_refresh)

    def _flush_live_refresh(self) -> None:
        self._refresh_timer = None
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
        except NoMatches:
            return
        follow = self._follow_tail
        self._render_content()
        if follow:
            self.call_after_refresh(self._scroll_tail_if_following)

    def _scroll_tail_if_following(self) -> None:
        if not self._follow_tail:
            return
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
        except NoMatches:
            return
        scroll.scroll_end(animate=False, immediate=True)

    def _is_at_bottom(self, scroll: VerticalScroll) -> bool:
        return scroll.scroll_offset.y + scroll.scrollable_content_region.height >= max(
            0, scroll.virtual_size.height - 2
        )

    def _update_position(self) -> None:
        try:
            scroll = self.query_one("#detail-scroll", VerticalScroll)
            counter = self.query_one("#detail-position", Static)
        except NoMatches:
            return
        total = scroll.virtual_size.height
        visible = scroll.scrollable_content_region.height
        top = scroll.scroll_offset.y + 1
        bottom = min(total, top + visible - 1)
        counter.update(f"{top}–{bottom}/{total}" if total > visible > 0 else "")

    def action_close(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)

    def action_scroll_up_line(self) -> None:
        self._cancel_exit_window()
        self._follow_tail = False
        self.query_one("#detail-scroll", VerticalScroll).scroll_up(animate=False, immediate=True)

    def action_scroll_down_line(self) -> None:
        self._cancel_exit_window()
        scroll = self.query_one("#detail-scroll", VerticalScroll)
        scroll.scroll_down(animate=False, immediate=True)
        self._follow_tail = self._is_at_bottom(scroll)

    def action_page_up(self) -> None:
        self._cancel_exit_window()
        self._follow_tail = False
        self.query_one("#detail-scroll", VerticalScroll).scroll_page_up(animate=False, immediate=True)

    def action_page_down(self) -> None:
        self._cancel_exit_window()
        scroll = self.query_one("#detail-scroll", VerticalScroll)
        scroll.scroll_page_down(animate=False, immediate=True)
        self._follow_tail = self._is_at_bottom(scroll)

    def action_scroll_top(self) -> None:
        self._cancel_exit_window()
        self._follow_tail = False
        self.query_one("#detail-scroll", VerticalScroll).scroll_home(animate=False, immediate=True)

    def action_scroll_bottom(self) -> None:
        self._cancel_exit_window()
        self._follow_tail = True
        self.query_one("#detail-scroll", VerticalScroll).scroll_end(animate=False, immediate=True)

    def action_prev_group(self) -> None:
        self._cancel_exit_window()
        if not self._group_offsets:
            return
        self._follow_tail = False
        scroll = self.query_one("#detail-scroll", VerticalScroll)
        current = scroll.scroll_offset.y
        earlier = [offset for offset in self._group_offsets if offset < current]
        target = earlier[-1] if earlier else self._group_offsets[0]
        scroll.scroll_to(y=max(0, target - 1), animate=False, immediate=True)

    def action_next_group(self) -> None:
        self._cancel_exit_window()
        if not self._group_offsets:
            return
        scroll = self.query_one("#detail-scroll", VerticalScroll)
        current = scroll.scroll_offset.y
        later = [offset for offset in self._group_offsets if offset > current + 1]
        target = later[0] if later else self._group_offsets[-1]
        scroll.scroll_to(y=max(0, target - 1), animate=False, immediate=True)
        self._follow_tail = target == self._group_offsets[-1] and self._is_at_bottom(scroll)


__all__ = [
    "TranscriptDetailScreen",
    "build_history_blocks",
    "render_detail_document",
]
