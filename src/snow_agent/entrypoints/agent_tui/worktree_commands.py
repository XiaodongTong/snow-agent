"""TUI ``/worktree`` slash command, ``WorktreeConfirmScreen`` card and exit notes."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from ...core.agent_plan import InteractionRequest
from ...core.agent_worktree import (
    WORKTREES_DIRNAME,
    WorktreeContext,
    WorktreeStatus,
    detect_git_repo,
    find_worktree_by_path,
    inspect_worktree,
    list_worktrees,
)
from ...core.errors import SnowError
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .palette import SNOW_COLORS
from .presentation import detail_rows, muted

_USAGE = "Usage: /worktree [status|list|enter [NAME] [--base REF]|exit [--remove]]"
_ENTER_USAGE = "Usage: /worktree enter [NAME] [--base REF]"
_EXIT_USAGE = "Usage: /worktree exit [--remove]"


def _config_dir_for(app: Any, worktree: WorktreeContext | None) -> Path | None:
    """Infer the worktree config dir without accessing private runtime members."""
    if worktree is not None and worktree.worktree_path.parent.parent.name == WORKTREES_DIRNAME:
        return worktree.worktree_path.parent.parent.parent
    return None


def _error_text(err: SnowError, prefix: str = "/worktree") -> str:
    steps = " ".join(err.next_steps or ())
    base = f"{prefix}: error[{err.code}]: {err.message}"
    return f"{base}\n  next: {steps}" if steps else base


def _parse_enter_args(tokens: list[str]) -> tuple[str | None, str | None]:
    name: str | None = None
    base_ref: str | None = None
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--base":
            if idx + 1 >= len(tokens) or not tokens[idx + 1].strip():
                raise SnowError("invalid_arguments", f"Missing value for --base. {_ENTER_USAGE}")
            if base_ref is not None:
                raise SnowError("invalid_arguments", f"Duplicate --base option. {_ENTER_USAGE}")
            base_ref = tokens[idx + 1]
            idx += 2
            continue
        if token.startswith("--base="):
            value = token.split("=", 1)[1]
            if not value.strip():
                raise SnowError("invalid_arguments", f"Missing value for --base. {_ENTER_USAGE}")
            if base_ref is not None:
                raise SnowError("invalid_arguments", f"Duplicate --base option. {_ENTER_USAGE}")
            base_ref = value
            idx += 1
            continue
        if token.startswith("-"):
            raise SnowError("invalid_arguments", f"Unknown option {token!r}. {_ENTER_USAGE}")
        if name is not None:
            raise SnowError(
                "invalid_arguments", f"Unexpected extra argument {token!r}. {_ENTER_USAGE}"
            )
        name = token
        idx += 1
    return name, base_ref


def _parse_exit_args(tokens: list[str]) -> bool:
    remove = False
    for token in tokens:
        if token == "--remove":
            remove = True
        else:
            raise SnowError("invalid_arguments", f"Unknown argument {token!r}. {_EXIT_USAGE}")
    return remove


def _status_rows(app: Any) -> list[Text]:
    wt: WorktreeContext | None = app._chat.worktree
    cfg = _config_dir_for(app, wt)
    if wt is not None and wt.managed:
        items: list[tuple[str, str | Text]] = [
            ("Status", Text("active (isolated worktree)", style=SNOW_COLORS["accent"])),
            ("Name", wt.name),
            ("Branch", wt.branch),
            ("Worktree", str(wt.worktree_path)),
        ]
        if app.workspace_path.resolve() != wt.worktree_path.resolve():
            items.append(("Workspace", str(app.workspace_path)))
        items.append(("Origin repo", str(wt.origin_repo_root)))
        if wt.origin_cwd.resolve() != wt.origin_repo_root.resolve():
            items.append(("Origin cwd", str(wt.origin_cwd)))
        items.append(("Base", f"{wt.base_ref} ({wt.base_commit[:12]})"))
        meta = find_worktree_by_path(wt.worktree_path, config_dir=cfg)
        if meta is not None:
            st = inspect_worktree(meta, config_dir=cfg)
            if st.dirty:
                count = len(st.changed_files)
                label = f"dirty ({count} changed)" if count else "dirty"
                items.append(("Changes", Text(label, style=SNOW_COLORS["warning"])))
            else:
                items.append(("Changes", Text("clean", style=SNOW_COLORS["success"])))
            items.append(("Ahead", f"{st.ahead_commits} commit(s)"))
        items.append(("Hint", muted("Use /worktree exit [--remove] to return to origin.")))
        return detail_rows(items)

    items = [
        ("Status", muted("none (working directly in current workspace)")),
        ("Workspace", str(app.workspace_path)),
    ]
    try:
        repo = detect_git_repo(app.workspace_path)
    except SnowError:
        items.append(("Git", muted("not a git repository")))
        return detail_rows(items)
    items.append(("Repository", str(repo.repo_root)))
    try:
        managed = list_worktrees(app.workspace_path, config_dir=cfg)
    except SnowError:
        managed = ()
    items.append(("Managed", str(len(managed))))
    items.append(("Hint", muted("Use /worktree enter [NAME] [--base REF] to enter one.")))
    return detail_rows(items)


def _format_list_row(item: WorktreeStatus, *, current_name: str | None) -> Text:
    is_current = current_name is not None and item.meta.name == current_name
    row = Text("* " if is_current else "  ", style=SNOW_COLORS["accent"] if is_current else "")
    row.append(item.meta.name, style="bold" if is_current else "")
    branch = item.current_branch or item.meta.branch
    row.append(f" ({branch})", style=SNOW_COLORS["detail"])
    markers: list[tuple[str, str]] = []
    if is_current:
        markers.append(("active", SNOW_COLORS["accent"]))
    elif item.active_session_ids:
        markers.append((f"active:{len(item.active_session_ids)}", SNOW_COLORS["accent"]))
    if not item.exists:
        markers.append(("missing", SNOW_COLORS["error"]))
    else:
        markers.append(
            ("dirty", SNOW_COLORS["warning"]) if item.dirty else ("clean", SNOW_COLORS["success"])
        )
        if item.ahead_commits > 0:
            markers.append((f"+{item.ahead_commits} ahead", SNOW_COLORS["warning"]))
    if markers:
        row.append(" · ", style=SNOW_COLORS["divider"])
        for idx, (label, style) in enumerate(markers):
            if idx:
                row.append(" ", style="")
            row.append(label, style=style)
    row.append(f"\n    {item.meta.worktree_path}", style=SNOW_COLORS["note"])
    return row


def _handle_list(app: Any) -> None:
    wt = app._chat.worktree
    cfg = _config_dir_for(app, wt)
    try:
        items = list_worktrees(app.workspace_path, config_dir=cfg)
    except SnowError as err:
        app._writer.post_line(_error_text(err, "/worktree list"), "error")
        return
    if not items:
        app._writer.post_result(
            "Managed worktrees · 0",
            [muted("No managed worktrees for this repository.")],
        )
        return
    current_name = wt.name if wt is not None and wt.managed else None
    rows = [_format_list_row(item, current_name=current_name) for item in items]
    app._writer.post_result(f"Managed worktrees · {len(items)}", rows)


def _handle_enter(app: Any, tokens: list[str]) -> None:
    try:
        name, base_ref = _parse_enter_args(tokens)
        ensured = app._chat.enter_worktree(name=name, base_ref=base_ref)
    except SnowError as err:
        app._writer.post_line(_error_text(err, "/worktree enter"), "error")
        return
    wt = ensured.context
    action = "Entered new worktree" if ensured.created else "Attached to worktree"
    items: list[tuple[str, str | Text]] = [
        ("Action", Text(f"{action} {wt.name!r}", style=SNOW_COLORS["accent"])),
        ("Branch", wt.branch),
        ("Path", str(ensured.effective_cwd)),
        ("Base", f"{wt.base_ref} ({wt.base_commit[:12]})"),
        ("Origin", str(wt.origin_cwd)),
    ]
    if ensured.copied_includes:
        items.append(("Includes", f"copied {len(ensured.copied_includes)} file(s)"))
    if ensured.subpath_fallback:
        items.append(
            ("Note", muted("Original subdirectory was absent at base; using worktree root."))
        )
    if ensured.dirty_origin:
        items.append(
            (
                "Warning",
                Text(
                    "Uncommitted changes in the origin workspace stay in origin"
                    " and were not copied into this worktree.",
                    style=SNOW_COLORS["warning"],
                ),
            )
        )
    app._writer.post_result("Worktree entered", detail_rows(items))


def _handle_exit(app: Any, tokens: list[str]) -> None:
    try:
        remove = _parse_exit_args(tokens)
        result = app._chat.exit_worktree(remove=remove)
    except SnowError as err:
        app._writer.post_line(_error_text(err, "/worktree exit"), "error")
        return
    name = str(result.get("name") or "")
    branch = str(result.get("branch") or "")
    wt_path = str(result.get("worktree_path") or "")
    cwd = str(result.get("cwd") or app.workspace_path)
    items: list[tuple[str, str | Text]] = [
        ("Workspace", cwd),
        ("Left", f"{name} ({branch})"),
    ]
    if remove:
        if result.get("removed"):
            status_text = (
                "removed (branch deleted)" if result.get("branch_deleted") else "removed"
            )
            items.append(("Cleanup", Text(status_text, style=SNOW_COLORS["success"])))
        else:
            reason = str(result.get("kept_reason") or "worktree could not be removed")
            items.append(("Cleanup", Text(f"kept · {reason}", style=SNOW_COLORS["warning"])))
            items.append(("Path", wt_path))
            items.append(
                (
                    "Hint",
                    muted(f"Force remove later with: snow agent worktree remove {name} --force"),
                )
            )
    else:
        items.append(("Cleanup", muted("kept worktree and branch intact")))
        items.append(("Path", wt_path))
        items.append(("Hint", muted(f"Remove later with: snow agent worktree remove {name}")))
    app._writer.post_result("Worktree exited", detail_rows(items))


def handle_worktree_command(app: Any, argument: str) -> None:
    """Dispatch ``/worktree [status|list|enter|exit]`` in the chat TUI."""
    app._input.set_draft("")
    raw = argument.strip()
    if not raw:
        app._writer.post_result("Worktree status", _status_rows(app))
        return
    try:
        tokens = shlex.split(raw)
    except ValueError as err:
        app._writer.post_line(f"/worktree: invalid arguments: {err}", "error")
        return
    sub = tokens[0].lower()
    rest = tokens[1:]
    if sub == "status":
        if rest:
            app._writer.post_line("Usage: /worktree status", "error")
            return
        app._writer.post_result("Worktree status", _status_rows(app))
        return
    if sub == "list":
        if rest:
            app._writer.post_line("Usage: /worktree list", "error")
            return
        _handle_list(app)
        return
    if sub == "enter":
        _handle_enter(app, rest)
        return
    if sub == "exit":
        _handle_exit(app, rest)
        return
    app._writer.post_line(f"Unknown subcommand {tokens[0]!r}. {_USAGE}", "error")


class WorktreeConfirmScreen(InlineCardScreen):
    """Inline confirmation card for model-requested ``EnterWorktree`` calls.

    All model-supplied text (name, branch, base ref, reason) is rendered with
    ``markup=False`` so Rich markup tokens display literally. ``esc`` and
    ``ctrl+c`` both dismiss as cancelled (no worktree created) and never leak
    into the app's quit confirmation window.
    """

    APPROVE = "approve"
    REJECT = "reject"

    CSS = (
        InlineCardScreen.CSS
        + """
    #worktree-body {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
    }
    #worktree-warning {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
        color: $warning;
    }
    #worktree-detail {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
        color: $text-muted;
    }
    #worktree-hint {
        margin: 0 0 1 0;
    }
    """
    )
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(
        self,
        preview: dict[str, Any],
        cancel_exit_window: Callable[[], None],
    ) -> None:
        super().__init__(cancel_exit_window)
        self._preview = dict(preview)
        self._name = str(self._preview.get("name") or "")
        self._branch = str(self._preview.get("branch") or "")
        self._base_ref = str(self._preview.get("base_ref") or "HEAD")
        self._short_commit = str(
            self._preview.get("short_commit")
            or self._preview.get("base_short")
            or str(self._preview.get("base_commit") or "")[:12]
        )
        self._dirty_origin = bool(self._preview.get("dirty_origin"))
        self._attaching = bool(self._preview.get("attaching") or self._preview.get("exists"))
        self._reason = str(self._preview.get("reason") or "")

    def _title_text(self) -> str:
        return "Attach to isolated worktree" if self._attaching else "Enter isolated worktree"

    def _body_text(self) -> str:
        name_line = f"{self._name} (existing)" if self._attaching else self._name
        base_line = (
            f"{self._base_ref} ({self._short_commit})" if self._short_commit else self._base_ref
        )
        lines = [
            f"Name:   {name_line}",
            f"Branch: {self._branch}",
            f"Base:   {base_line}",
        ]
        if self._reason:
            lines.append(f"Reason: {self._reason}")
        return "\n".join(lines)

    def _choices(self) -> tuple[tuple[str, str, str], ...]:
        approve_desc = (
            "Attach and switch this session into the existing worktree (preserves history)."
            if self._attaching
            else "Create and switch this session into the isolated worktree (preserves history)."
        )
        return (
            (self.APPROVE, "Approve and enter worktree", approve_desc),
            (
                self.REJECT,
                "Reject (stay in current workspace)",
                "Decline without creating a worktree and keep working in the current workspace.",
            ),
        )

    def compose(self) -> ComposeResult:
        self._title_widget = Static(self._title_text(), classes="card-title", markup=False)
        self._counter = Static("", classes="card-count", markup=False)
        self._body_widget = Static(self._body_text(), id="worktree-body", markup=False)
        self._warning_widget = Static(
            (
                "Note: uncommitted changes in the origin workspace will stay in origin"
                " and will NOT be carried into this worktree."
            ),
            id="worktree-warning",
            markup=False,
        )
        self._options = PickerList(id="worktree-options", counter=self._counter, noun="options")
        self._detail = Static("", id="worktree-detail", markup=False)
        self._hint = Static(
            "↑/↓ move · enter select · esc cancel",
            id="worktree-hint",
            classes="card-hint",
            markup=False,
        )
        with Vertical(classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield self._title_widget
                yield self._counter
            yield self._body_widget
            if self._dirty_origin:
                yield self._warning_widget
            yield self._options
            yield self._detail
            yield self._hint

    def on_mount(self) -> None:
        self.watch(self._options, "highlighted", self._show_detail)
        self._options.set_rows(
            PickerOption(label, id=choice_id) for choice_id, label, _ in self._choices()
        )
        self._options.focus()

    def on_key(self, event: events.Key) -> None:
        self._cancel_exit_window()

    def _show_detail(self, highlighted: int | None) -> None:
        if highlighted is None:
            return
        option = self._options.get_option_at_index(highlighted)
        desc = next((text for cid, _, text in self._choices() if cid == option.id), "")
        self._detail.update(desc)

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss({"approved": False, "status": "cancelled"})

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        self._cancel_exit_window()
        if event.option.id == self.APPROVE:
            base_ref = None if (self._attaching and self._base_ref == "HEAD") else self._base_ref
            self.dismiss({"approved": True, "name": self._name, "base_ref": base_ref})
            return
        self.dismiss({"approved": False, "status": "rejected"})


def worktree_decision_summary(
    request: InteractionRequest,
    result: dict[str, Any],
    *,
    active_worktree: WorktreeContext | None = None,
) -> list[tuple[str, str]]:
    """Format concise transcript summary lines for an ``EnterWorktree`` decision."""
    preview = getattr(request, "worktree", None) or {}
    name = str(result.get("name") or preview.get("name") or "")
    branch = str(preview.get("branch") or "")
    if result.get("approved"):
        if active_worktree is not None and active_worktree.managed:
            return [
                (
                    f"worktree approved · entered {active_worktree.name}"
                    f" ({active_worktree.branch})",
                    "user",
                )
            ]
        label = f"{name} ({branch})" if branch else name
        return [(f"worktree approved · failed to enter {label}".strip(), "note")]
    status = str(result.get("status") or "rejected")
    if status == "cancelled":
        return [("worktree request cancelled · staying in current workspace", "note")]
    return [("worktree request rejected · staying in current workspace", "note")]


def format_exit_worktree_note(worktree: WorktreeContext) -> str:
    """Format the exit reminder when leaving interactive chat inside a managed worktree."""
    return (
        f"Leaving chat while in managed worktree {worktree.name!r}"
        f" (branch {worktree.branch}, path {worktree.worktree_path})."
        " Worktree kept intact."
        f" Clean up with 'snow agent worktree remove {worktree.name}'"
        " or '/worktree exit --remove'."
    )


__all__ = [
    "WorktreeConfirmScreen",
    "format_exit_worktree_note",
    "handle_worktree_command",
    "worktree_decision_summary",
]
