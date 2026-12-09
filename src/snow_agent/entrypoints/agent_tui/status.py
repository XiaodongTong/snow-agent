"""Single-line chat status formatting and workspace branch lookup."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.text import Text

from ...core.agent_usage import ContextUsageSnapshot, format_status_usage
from .goal_commands import goal_status_view
from .palette import SNOW_COLORS
from .presentation import SEPARATOR, context_meter, context_style
from .tool_detail import clip_cells

if TYPE_CHECKING:
    from .session import ChatSession

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
STATUS_TICK_SECONDS = 0.12


def activity_prefix(elapsed: float, active_elapsed: float) -> str:
    frame = SPINNER_FRAMES[int(elapsed / STATUS_TICK_SECONDS) % len(SPINNER_FRAMES)]
    minutes, seconds = divmod(int(active_elapsed), 60)
    return f"{frame} {minutes}:{seconds:02} · "


def _with_bg_badge(
    text: str, bg_count: int, width: int, *, cmd_hint: bool = False
) -> str:
    """Attach ``⟳ N bg`` (and optionally ``/bg``) to ``text`` within ``width``."""
    if bg_count <= 0:
        return text
    badge = f" · ⟳ {bg_count} bg"
    if cmd_hint and cell_len(text + badge + " · /bg") <= width:
        return text + badge + " · /bg"
    if cell_len(text + badge) <= width:
        return text + badge
    if width > cell_len(badge) + 2:
        return clip_cells(text, width - cell_len(badge)) + badge
    return clip_cells(f"⟳ {bg_count} bg", width)


def activity_status(chat: ChatSession, width: int, exit_prompt: str | None) -> tuple[str, str]:
    """The activity row's text and state class, with the key hints that fit.

    Idle and nothing to report is an empty text.
    """
    if exit_prompt:
        return exit_prompt, "status-exit"
    bg_count = int(getattr(chat, "background_running_count", 0) or 0)
    recovery = getattr(chat, "model_wait", None)
    steer_applied = getattr(chat, "awaiting_steered_response", False)
    steer_pending = bool(chat.pending_steers)
    if recovery is not None and not chat.stopping and not steer_pending:
        label = (
            f"steer applied · limited again · retry at {recovery.deadline}"
            if steer_applied else f"{recovery.reason} · {recovery.deadline}"
        )
        return clip_cells(f"{label} · ctrl+c cancel", width), "status-paused"
    pending_request = getattr(chat, "pending_request", None)
    if pending_request is not None and not chat.turn_running:
        label = f"{pending_request.recovery.reason} · /retry · /retry cancel"
        return clip_cells(label, width), "status-paused"
    goal_view = goal_status_view(chat, width=width)
    if goal_view is not None:
        text, state = goal_view
        if bg_count > 0:
            text = _with_bg_badge(text, bg_count, width)
        steer_hint = " · enter steer"
        if chat.goal_running and not chat.stopping and cell_len(text + steer_hint) <= width:
            text += steer_hint
        return text, state
    if chat.stopping:
        return _with_bg_badge("stopping…", bg_count, width), "status-busy"
    if chat.turn_running:
        bg_part = f" · ⟳ {bg_count} bg" if bg_count > 0 else ""
        stop_hint = " · ctrl+c stop"
        steer_hint = " · enter steer" if not steer_pending else ""
        if steer_pending or steer_applied:
            text = "steering…" if steer_pending else "steer applied · awaiting reply…"
            for hint in (bg_part, stop_hint, steer_hint):
                if cell_len(text + hint) <= width:
                    text += hint
            return clip_cells(text, width), "status-busy"
        if chat.current_tool:
            phase = f"tool: {chat.current_tool}…"
        else:
            phase = "generating…" if chat.streaming_text else "thinking…"
        if width <= cell_len(bg_part + stop_hint):
            return clip_cells(f"⟳ {bg_count} bg · ctrl+c stop" if bg_count else "ctrl+c stop", width), "status-busy"
        tail = bg_part + stop_hint
        if cell_len(phase + tail + steer_hint) <= width:
            tail += steer_hint
        return clip_cells(phase, width - cell_len(tail)) + tail, "status-busy"
    pending = ", ".join(
        f"{count} {label}"
        for count, label in (
            (len(chat.pending_steers), "steer"), (len(chat.pending_queues), "queued"),
        )
        if count
    )
    if pending and chat.queue_paused:
        text = f"paused ({pending}) · enter resume"
        if cell_len(text) > width:
            text = "paused · enter resume"
        if bg_count > 0:
            text = _with_bg_badge(text, bg_count, width)
        for hint in (" · ↑ edit", " · ctrl+p steer" if not chat.pending_steers else ""):
            if cell_len(text + hint) <= width:
                text += hint
        return text, "status-paused"
    if chat.last_outcome == "failed":
        return _with_bg_badge("failed · retry or /model", bg_count, width), "status-error"
    # Idle has no state label: the row only reports what is still going on
    # (background commands, pending items) or a stopped turn. Empty text
    # hides the row.
    stopped = chat.last_outcome == "cancelled"
    if bg_count > 0 and not stopped:
        text = f"⟳ {bg_count} bg"
        if cell_len(text + " · /bg") <= width:
            text += " · /bg"
        if pending and cell_len(text + f" · {pending}") <= width:
            text += f" · {pending}"
        return text, "status-idle"
    text = "stopped" if stopped else ""
    if bg_count > 0:
        text = _with_bg_badge(text, bg_count, width, cmd_hint=True)
    if pending:
        text = f"{text} · {pending}" if text else pending
    return text, "status-idle"


def fast_branch(workspace: Path) -> str:
    """Read a named HEAD directly from ``.git/HEAD`` without spawning git."""
    try:
        current = workspace.resolve()
    except OSError:
        return ""
    for directory in (current, *current.parents):
        dot_git = directory / ".git"
        try:
            if dot_git.is_dir():
                head_path = dot_git / "HEAD"
            elif dot_git.is_file():
                pointer = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if not pointer.startswith("gitdir:"):
                    return ""
                git_dir = Path(pointer.removeprefix("gitdir:").strip())
                if not git_dir.is_absolute():
                    git_dir = (directory / git_dir).resolve()
                head_path = git_dir / "HEAD"
            else:
                continue
            head = head_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        if head.startswith("ref: refs/heads/"):
            return head.removeprefix("ref: refs/heads/")
        return ""
    return ""


def current_branch(workspace: Path) -> str:
    """Read a named HEAD from a worktree, including an unborn branch."""
    try:
        result = subprocess.run(
            ["git", "-C", str(workspace), "symbolic-ref", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    ref = result.stdout.strip()
    if result.returncode != 0 or not ref.startswith("refs/heads/"):
        return ""
    return ref.removeprefix("refs/heads/")


def workspace_path_label(workspace: Path) -> str:
    home = Path.home().resolve()
    if workspace == home:
        return "~"
    if workspace.is_relative_to(home):
        path = f"~/{workspace.relative_to(home)}"
    else:
        path = str(workspace)
    return Text(" ".join(path.splitlines())).plain.replace("\t", " ")


def _workspace_label(path: str, branch: str, width: int) -> Text:
    # Keep the named branch whole when possible. Long branch names still
    # leave space for the last directory, and shorten from the left too.
    path_minimum = min(cell_len(path.rsplit("/", 1)[-1]) or 1, max(1, width // 2))
    branch_width = width - path_minimum - 3
    suffix = ""
    if branch and branch_width > 0:
        suffix = f" ({clip_cells(branch, branch_width, from_left=True)})"
    path_width = width - cell_len(suffix)
    if path.startswith("~/") and cell_len(path) > path_width >= 4:
        path = "~/" + clip_cells(path[2:], path_width - 2, from_left=True)
    else:
        path = clip_cells(path, path_width, from_left=True)
    out = Text(path, style=SNOW_COLORS["note"])
    if suffix:
        out.append(suffix, style=SNOW_COLORS["detail"])
    return out


def status_metadata(
    width: int,
    *,
    path: str,
    branch: str,
    model: str,
    thinking: str,
    views: tuple[str, ...],
    usage: ContextUsageSnapshot | None,
    mode: str = "auto",
) -> tuple[Text, Text]:
    """Allocate one row between the workspace and the model, view and usage badges.

    ``model`` and ``thinking`` form one label (``<model> · <intensity>``). When
    the row is narrow the name gives way and the intensity stays whole. The
    session ``mode`` is the first badge: ``plan`` is the last thing to go (it
    marks the session read-only); ``auto``, the quiet default, only appears
    while the model label keeps its whole name beside it.
    """
    separator = SEPARATOR
    gap = 2
    path_tail = path.rsplit("/", 1)[-1]
    branch_suffix = f" ({branch})" if branch else ""
    path_floor = min(cell_len(path_tail + branch_suffix) + 3, width // 3)
    model_floor = min(cell_len(model), 10)
    metadata_width = max(0, width - path_floor - gap)
    percent, total = format_status_usage(usage) if usage is not None else (None, None)
    ratio = usage.context_ratio if usage is not None and usage.context_ratio is not None else 0
    badge = (mode,) if mode else ()
    badge_key = "warning" if mode == "plan" else "note"
    name_cells = cell_len(model) + (cell_len(separator + thinking) if thinking else 0)
    badge_cost = cell_len(separator) + cell_len(mode) if badge else 0

    def badges(
        view_labels: tuple[str, ...], slots: int, tokens: str | None, mode_labels: tuple[str, ...]
    ) -> Text:
        parts = [Text(label, style=SNOW_COLORS[badge_key]) for label in mode_labels]
        parts.extend(Text(view, style=SNOW_COLORS["accent"]) for view in view_labels)
        if percent:
            context = Text("ctx ", style=context_style(ratio))
            if slots:
                context.append_text(context_meter(ratio, slots))
                context.append(" ")
            context.append(percent)
            parts.append(context)
        if tokens:
            parts.append(Text(f"tok {tokens}", style=SNOW_COLORS["note"]))
        return Text(separator, style=SNOW_COLORS["divider"]).join(parts)

    def mode_badge(view_labels: tuple[str, ...], slots: int, tokens: str | None) -> tuple[str, ...]:
        if not badge or mode == "plan":
            return badge
        rest = badges(view_labels, slots, tokens, ())
        taken = rest.cell_len + (cell_len(separator) if rest else 0)
        return badge if name_cells + badge_cost + taken <= metadata_width else ()

    short_views = tuple(view.removesuffix("-only").removeprefix("tool-") for view in views)
    fallback_total = None if percent else total
    variants = (
        (views, 5, total),
        (short_views, 5, fallback_total),
        (short_views, 3, fallback_total),
        (short_views, 0, fallback_total),
        ((), 0, fallback_total),
        ((), 0, None),
    )
    for variant in variants:
        details = badges(*variant, mode_badge(*variant))
        details_width = details.cell_len + (cell_len(separator) if details else 0)
        if model_floor + details_width <= metadata_width:
            break
    else:
        # At very small widths even the lower-priority model can disappear.
        details.truncate(metadata_width, overflow="ellipsis")
        return _workspace_label(path, branch, width - details.cell_len - gap), details

    right = _model_rich(model, thinking, metadata_width - details_width)
    if details:
        right.append(separator, style=SNOW_COLORS["divider"])
        right.append_text(details)
    return _workspace_label(path, branch, width - right.cell_len - gap), right


def _model_text(model: str, thinking: str, cells: int) -> str:
    """The model label in ``cells`` columns: the name is clipped, the intensity is kept."""
    suffix = f"{SEPARATOR}{thinking}" if thinking else ""
    if cells - cell_len(suffix) < 2:
        return clip_cells(model + suffix, cells)
    return clip_cells(model, cells - cell_len(suffix)) + suffix


def _model_rich(model: str, thinking: str, cells: int) -> Text:
    """Styled ``<model> · <intensity>`` fitting ``cells`` columns."""
    if not thinking:
        return Text(clip_cells(model, cells), style=SNOW_COLORS["tool"])
    suffix = f"{SEPARATOR}{thinking}"
    if cells - cell_len(suffix) < 2:
        return Text(clip_cells(model + suffix, cells), style=SNOW_COLORS["tool"])
    out = Text(clip_cells(model, cells - cell_len(suffix)), style=SNOW_COLORS["tool"])
    out.append(SEPARATOR, style=SNOW_COLORS["divider"])
    out.append(thinking, style=SNOW_COLORS["secondary"])
    return out
