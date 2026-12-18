"""Atomic inline image selections with the same undo history as text."""

from __future__ import annotations

from dataclasses import dataclass

from textual.widgets import TextArea
from textual.widgets.text_area import Edit, EditResult, Location, Selection

from ...core.agent_images import ImagePart, ImagePrompt, ImageSpan, images_of, prompt_slice


@dataclass
class _ImageEdit(Edit):
    """Move attachment ranges with Textual's edit, including undo and redo."""

    before: tuple[ImageSpan, ...]

    def do(self, text_area: ImageTextArea, record_selection: bool = True) -> EditResult:
        index = text_area.document.get_index_from_location
        start, end = index(self.top), index(self.bottom)
        result = super().do(text_area, record_selection)
        # Use actual document offsets: pasted newlines can be normalized.
        delta = index(result.end_location) - end
        text_area.images = (
            *(s for s in self.before if s.end <= start),
            *(s.shifted(start) for s in images_of(self.text)),
            *(s.shifted(delta) for s in self.before if s.start >= end),
        )
        return result

    def undo(self, text_area: ImageTextArea) -> EditResult:
        result = super().undo(text_area)
        text_area.images = self.before
        return result


class ImageTextArea(TextArea):
    images: tuple[ImageSpan, ...] = ()

    @property
    def draft(self) -> str:
        return ImagePrompt(self.text, self.images) if self.images else self.text

    def load_text(self, text: str) -> None:
        self.images = images_of(text)
        super().load_text(str(text))

    def insert_image(self, image: ImagePart) -> None:
        start, end = sorted(self.selection)
        index = self.document.get_index_from_location
        left, right = index(start), index(end)
        prefix = " " if any(s.end == left for s in self.images) else ""
        suffix = " " if any(s.start == right for s in self.images) else ""
        prompt = ImagePrompt(prefix + image.label + suffix, (ImageSpan(len(prefix), image),))
        self.replace(prompt, start, end, maintain_selection_offset=False)

    def _expand(self, start: Location, end: Location) -> tuple[Location, Location]:
        """Expand partial hits from word movement, wrapped rows or deletions."""
        index = self.document.get_index_from_location
        location = self.document.get_location_from_index
        left, right = index(start), index(end)
        for span in self.images:
            if span.start < left < span.end:
                start = location(span.start)
            if span.start < right < span.end:
                end = location(span.end)
        return start, end

    def _validate_selection(self, selection: Selection) -> Selection:
        selection = super()._validate_selection(selection)
        if not self.images:
            return selection
        start, end = self._expand(*sorted(selection))
        # Keep the cursor on the first cell when landing inside an image.
        if selection.start >= selection.end:
            return Selection(end, start)
        return Selection(start, end)

    def action_cursor_left(self, select: bool = False) -> None:
        if not select and self.images and not self.selection.is_empty:
            start, end = sorted(self.selection)
            index = self.document.get_index_from_location
            left, right = index(start), index(end)
            if any(s.start == left and s.end == right for s in self.images):
                if start == (0, 0):
                    return
                # Between adjacent markers stop on the separating space.
                if self.text[left - 1] == " ":
                    self.move_cursor(self.document.get_location_from_index(left - 1))
                    return
        super().action_cursor_left(select)

    def action_cursor_right(self, select: bool = False) -> None:
        if not select and self.images and self.selection.is_empty:
            cursor = self.document.get_index_from_location(self.cursor_location)
            if self.text[cursor : cursor + 1] == " " and any(
                s.start == cursor + 1 for s in self.images
            ):
                self.move_cursor(self.document.get_location_from_index(cursor + 2))
                return
        super().action_cursor_right(select)

    def _deletion_range(self, start: Location, end: Location) -> tuple[Location, Location]:
        start, end = self._expand(start, end)
        index = self.document.get_index_from_location
        location = self.document.get_location_from_index
        left, right = index(start), index(end)
        # Remove one separator when deleting a single image from a group.
        if any(s.start == left and s.end == right for s in self.images):
            if self.text[right : right + 1] == " " and any(
                s.start == right + 1 for s in self.images
            ):
                end = location(right + 1)
            elif self.text[left - 1 : left] == " " and any(s.end == left - 1 for s in self.images):
                start = location(left - 1)
        return start, end

    def edit(self, edit: Edit) -> EditResult:
        if not self.images and not images_of(edit.text):
            return super().edit(edit)
        expand = self._expand if edit.text else self._deletion_range
        start, end = expand(edit.top, edit.bottom)
        return super().edit(
            _ImageEdit(edit.text, start, end, edit.maintain_selection_offset, self.images)
        )

    def draft_range(self, start: Location, end: Location) -> str:
        start, end = self._deletion_range(*sorted((start, end)))
        index = self.document.get_index_from_location
        return prompt_slice(self.draft, index(start), index(end))
