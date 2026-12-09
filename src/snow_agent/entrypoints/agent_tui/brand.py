"""Snow brand mark (Glacier Crystal) and inline banner composition.

Pure Rich presentation with no Textual dependency: renders a crisp 6-row ×
13-column half-block pixel snowflake (``▀`` / ``▄`` / ``█``) using a
sky-cyan to alpine-blue to aurora-violet truecolor gradient with transparent
empty pixels so the mark reads clearly on both light and dark terminal
backgrounds.
"""

from __future__ import annotations

import math

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from .palette import SNOW_COLORS
from .presentation import SEPARATOR
from .tool_detail import clip_cells

#: 12×13 pixel bitmap of the Glacier Crystal snowflake (renders as 6 rows × 13 cols).
SNOWFLAKE_PIXELS: tuple[str, ...] = (
    "......#......",
    "....#.#.#....",
    ".#...###...#.",
    "..##..#..##..",
    ".#.###.###.#.",
    "....#.#.#....",
    "....#.#.#....",
    ".#.###.###.#.",
    "..##..#..##..",
    ".#...###...#.",
    "....#.#.#....",
    "......#......",
)

#: Visual width and height (in terminal cells) of the rendered snowflake mark.
LOGO_WIDTH = len(SNOWFLAKE_PIXELS[0])
LOGO_HEIGHT = len(SNOWFLAKE_PIXELS) // 2

#: Horizontal gap between the 13-col bitmap (cols 0 and 12 are empty margins)
#: and the metadata column: col 0 aligns lit pixels at column 1 (matching ``❯``
#: and the context row), and col 12 + gutter gives 3 visual spaces of separation.
_LOGO_GUTTER = 2

#: Minimum terminal width for the side-by-side logo + metadata banner.
BANNER_LOGO_MIN_WIDTH = 44

#: Monotonic radial-to-vertical Glacier Crystal gradient: luminous sky-ice core
#: into cyan upper arms, alpine blue mid facets and aurora violet lower arms,
#: with every stop saturated enough to read clearly on both white and dark themes.
_CORE_STOPS: tuple[tuple[float, str], ...] = (
    (0.22, "#7DD3FC"),
    (0.42, "#56C2F6"),
)
_VERTICAL_STOPS: tuple[tuple[float, str], ...] = (
    (0.35, "#38BDF8"),
    (0.68, "#608FF7"),
    (1.01, "#8B7CF6"),
)


def _pixel_color(row: int, col: int, rows: int, cols: int) -> str:
    """Sky-cyan core and top-to-bottom glacier-blue to aurora-violet color for one lit pixel."""
    cx = (cols - 1) / 2.0
    cy = (rows - 1) / 2.0
    dist = math.hypot(col - cx, row - cy) / math.hypot(cx, cy)
    for threshold, color in _CORE_STOPS:
        if dist < threshold:
            return color
    t = row / max(1, rows - 1)
    for threshold, color in _VERTICAL_STOPS:
        if t < threshold:
            return color
    return _VERTICAL_STOPS[-1][1]


def render_snowflake_logo(*, styled: bool = True) -> list[Text]:
    """Render the 6×13 Glacier Crystal snowflake using half-block pixels.

    Empty half-cells never set a background color so the logo stays native
    on dark, light, or transparent terminals. When ``styled`` is ``False``,
    returns unstyled monochrome half-blocks.
    """
    rows = len(SNOWFLAKE_PIXELS)
    cols = LOGO_WIDTH
    out: list[Text] = []
    for r in range(0, rows, 2):
        top_row = SNOWFLAKE_PIXELS[r]
        bot_row = SNOWFLAKE_PIXELS[r + 1] if r + 1 < rows else "." * cols
        line = Text()
        for c in range(cols):
            top_on = top_row[c] == "#"
            bot_on = bot_row[c] == "#"
            if not top_on and not bot_on:
                line.append(" ")
                continue
            if not styled:
                line.append("█" if (top_on and bot_on) else ("▀" if top_on else "▄"))
                continue
            if top_on and bot_on:
                top_color = _pixel_color(r, c, rows, cols)
                bot_color = _pixel_color(r + 1, c, rows, cols)
                if top_color == bot_color:
                    line.append("█", style=Style(color=top_color))
                else:
                    line.append("▀", style=Style(color=top_color, bgcolor=bot_color))
            elif top_on:
                line.append("▀", style=Style(color=_pixel_color(r, c, rows, cols)))
            else:
                line.append("▄", style=Style(color=_pixel_color(r + 1, c, rows, cols)))
        out.append(line)
    return out


def _format_title_line(title: str, width: int, *, styled: bool) -> Text:
    """Format ``snow-agent X.Y.Z`` with Glacier Blue title and ice-cyan version."""
    clipped = clip_cells(title, max(1, width))
    if not styled:
        return Text(clipped)
    name, sep, version = clipped.partition(" ")
    row = Text()
    row.append(name, style=Style(color=SNOW_COLORS["brand"], bold=True))
    if sep:
        row.append(" ")
        row.append(version, style=Style(color=SNOW_COLORS["secondary"]))
    return row


def _format_model_line(model: str, width: int, *, styled: bool) -> Text:
    """Format ``<model> · <intensity>`` keeping the intensity whole when clipping."""
    max_width = max(1, width)
    if SEPARATOR in model:
        name, intensity = model.split(SEPARATOR, 1)
        suffix = f"{SEPARATOR}{intensity}"
        if max_width - cell_len(suffix) >= 2:
            name = clip_cells(name, max_width - cell_len(suffix))
            if not styled:
                return Text(f"{name}{suffix}")
            row = Text()
            row.append(name)
            row.append(SEPARATOR, style=Style(color=SNOW_COLORS["divider"]))
            row.append(intensity, style=Style(color=SNOW_COLORS["secondary"]))
            return row
    clipped = clip_cells(model, max_width)
    return Text(clipped)


def _format_workspace_line(
    workspace: str, branch: str, width: int, *, styled: bool
) -> Text:
    """Format the workspace path and optional ``(branch)`` clipped to ``width``."""
    max_width = max(1, width)
    path_tail = workspace.rsplit("/", 1)[-1] or workspace
    path_min = min(cell_len(path_tail) or 1, max(1, max_width // 2))
    branch_budget = max_width - path_min - 3
    branch_text = ""
    if branch and branch_budget > 0:
        branch_text = f" ({clip_cells(branch, branch_budget, from_left=True)})"
    path_budget = max(1, max_width - cell_len(branch_text))
    if workspace.startswith("~/") and cell_len(workspace) > path_budget >= 4:
        path_text = "~/" + clip_cells(workspace[2:], path_budget - 2, from_left=True)
    else:
        path_text = clip_cells(workspace, path_budget, from_left=True)
    if not styled:
        return Text(path_text + branch_text)
    row = Text()
    row.append(path_text, style=Style(color=SNOW_COLORS["note"]))
    if branch_text:
        row.append(branch_text, style=Style(color=SNOW_COLORS["detail"]))
    return row


def render_banner_rows(
    title: str,
    model: str,
    *,
    width: int,
    workspace: str = "",
    branch: str = "",
    styled: bool = True,
) -> list[Text]:
    """Build the startup banner rows for the given terminal ``width``.

    Wide terminals (``width >= 44``) show the 6-row Glacier Crystal snowflake on
    the left with vertically centered title, model and workspace metadata on the
    right. Narrow terminals fall back to a compact ``❄``-anchored header so
    lines never collide or wrap awkwardly.
    """
    avail = max(1, width)
    if avail < BANNER_LOGO_MIN_WIDTH:
        return _render_compact_banner(
            title, model, workspace=workspace, branch=branch, width=avail, styled=styled
        )

    logo_rows = render_snowflake_logo(styled=styled)
    right_width = max(1, avail - LOGO_WIDTH - _LOGO_GUTTER)
    title_row = _format_title_line(title, right_width, styled=styled)
    model_row = _format_model_line(model, right_width, styled=styled)
    # Center the metadata block symmetrically beside the 6-row snowflake:
    # - with workspace: rows 1–4 (title, rule, model, workspace) -> 1 row top & bottom
    # - without workspace: rows 2 (title), 3 (model) -> 2 rows top & bottom
    if workspace:
        info_by_row: dict[int, Text] = {
            1: title_row,
            2: Text(
                "─" * title_row.cell_len,
                style=SNOW_COLORS["divider"] if styled else "",
            ),
            3: model_row,
            4: _format_workspace_line(workspace, branch, right_width, styled=styled),
        }
    else:
        info_by_row = {2: title_row, 3: model_row}

    gutter = " " * _LOGO_GUTTER
    rows: list[Text] = []
    for idx, logo_row in enumerate(logo_rows):
        info_row = info_by_row.get(idx)
        if info_row is not None:
            combined = Text()
            combined.append_text(logo_row)
            combined.append(gutter)
            combined.append_text(info_row)
            rows.append(combined)
        else:
            trimmed = logo_row.copy()
            trimmed.rstrip()
            rows.append(trimmed)
    return rows


def _render_compact_banner(
    title: str,
    model: str,
    *,
    workspace: str,
    branch: str,
    width: int,
    styled: bool,
) -> list[Text]:
    """Compact header for narrow terminals (< 44 cols) without the side-by-side logo."""
    prefix = "❄ " if width >= 4 else ""
    title_row = Text()
    if prefix:
        title_row.append(
            prefix, style=Style(color=SNOW_COLORS["accent"]) if styled else ""
        )
    title_row.append_text(
        _format_title_line(title, max(1, width - cell_len(prefix)), styled=styled)
    )
    indent = " " * min(2, max(0, width - 1))
    detail_width = max(1, width - len(indent))
    model_row = Text(indent)
    model_row.append_text(_format_model_line(model, detail_width, styled=styled))
    rows = [title_row, model_row]
    if workspace:
        ws_row = Text(indent)
        ws_row.append_text(
            _format_workspace_line(workspace, branch, detail_width, styled=styled)
        )
        rows.append(ws_row)
    return rows


#: Minimum terminal height for the 6-row logo header in the full-screen setup app.
SETUP_LOGO_MIN_HEIGHT = 24


def render_setup_header(
    title: str, subtitle: str = "", *, width: int = 72, height: int = 24
) -> Text:
    """Branded Glacier Crystal snowflake header for the full-screen first-run setup app."""
    if width < BANNER_LOGO_MIN_WIDTH or height < SETUP_LOGO_MIN_HEIGHT:
        header = Text()
        header.append("❄ ", style=Style(color=SNOW_COLORS["accent"]))
        header.append(title, style=Style(color=SNOW_COLORS["brand"], bold=True))
        if subtitle:
            header.append(SEPARATOR, style=Style(color=SNOW_COLORS["divider"]))
            header.append(subtitle, style=Style(color=SNOW_COLORS["note"]))
        return header
    logo_rows = render_snowflake_logo(styled=True)
    right_width = max(1, width - LOGO_WIDTH - _LOGO_GUTTER)
    info = [Text(clip_cells(title, right_width), style=Style(color=SNOW_COLORS["brand"], bold=True))]
    if subtitle:
        info.append(
            Text(clip_cells(subtitle, right_width), style=Style(color=SNOW_COLORS["secondary"]))
        )
    top_offset = (LOGO_HEIGHT - len(info)) // 2
    gutter = " " * _LOGO_GUTTER
    result = Text()
    for idx, logo_row in enumerate(logo_rows):
        if idx:
            result.append("\n")
        info_idx = idx - top_offset
        if 0 <= info_idx < len(info):
            result.append_text(logo_row)
            result.append(gutter)
            result.append_text(info[info_idx])
        else:
            trimmed = logo_row.copy()
            trimmed.rstrip()
            result.append_text(trimmed)
    return result
