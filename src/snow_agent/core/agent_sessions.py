"""Built-in agent session domain service: open, resume, persist, list.

Coordinates the session store, the exclusive session locks and model
resolution for every frontend. Sessions and delegated tasks are strictly
separate domains: this module never touches ``tasks.sqlite3``, ``TaskStore``
or any adapter, and all its errors use the ``session_*`` codes with
wording that always says "session", never "task".
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import agent_live
from . import platform_fs as fs
from .agent_background import find_orphaned_background_commands, format_orphaned_background_notice
from .agent_buddy_context import BuddyTurn
from .agent_buddy_store import append_buddy_turn
from .agent_events import TurnCancelled, TurnEvent, TurnFailed
from .agent_evidence import EvidencePolicy
from .agent_models import (
    _CONTROL_RE,
    MODELS_LOCK_FILENAME,
    ModelsConfig,
    ThinkingChoice,
    _invalid,
    _parse_document,
    select_model,
    select_reasoning,
    thinking_choices,
)
from .agent_progress import TurnProgress
from .agent_recovery import PendingRequest
from .agent_session_codec import (
    derive_session_summary,
    derive_session_title,
    message_to_public_dict,
    new_session_id,
    thinking_to_public_dict,
    validate_session_id,
)
from .agent_session_store import (
    LoadedSession,
    ReplayTurn,
    SessionLock,
    SessionRecord,
    SessionStore,
    TurnRecord,
    decode_cursor,
    encode_cursor,
)
from .agent_summary import Checkpoint
from .agent_turn_journal import TurnJournal
from .agent_unfinished import UnfinishedTurn
from .agent_worktree import (
    WorktreeContext,
    bind_worktree_owner,
    detect_git_repo,
    find_worktree_by_path,
)
from .config_yaml import atomic_write_yaml, locked_yaml
from .errors import SnowError
from .logutil import log_event
from .model_messages import NeutralMessage, TextPart, neutral_user_message


def _limit_value(raw: Any, *, low: int, high: int, flag: str) -> int | None:
    """Validate one pagination bound; ``None`` keeps the command's default."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as err:
        raise SnowError(
            "invalid_option_value",
            f"The {flag} value must be a number between {low} and {high},"
            f" got {raw!r}.",
            next_steps=(f"Pass {flag} as an integer between {low} and {high}.",),
        ) from err
    if not low <= value <= high:
        raise SnowError(
            "invalid_option_value",
            f"The {flag} value must be between {low} and {high}, got {value}.",
            next_steps=(f"Pass {flag} as an integer between {low} and {high}.",),
        )
    return value


def session_to_public_dict(record: SessionRecord) -> dict[str, Any]:
    """The JSON view of one session listing row."""
    doc: dict[str, Any] = {
        "session_id": record.session_id,
        "cwd": record.cwd,
        "model_id": record.model_id,
        "thinking": thinking_to_public_dict(record.thinking),
        "title": record.title,
        "summary": record.summary,
        "turn_count": record.turn_count,
        "message_count": record.message_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "active": record.active,
    }
    if record.worktree is not None:
        doc["worktree"] = dict(record.worktree)
    return doc


def turn_to_public_dict(turn: TurnRecord) -> dict[str, Any]:
    """The JSON view of one stored turn."""
    return {
        "turn_no": turn.turn_no,
        "model_id": turn.model_id,
        "thinking": thinking_to_public_dict(turn.thinking),
        "user_preview": turn.user_preview,
        "reply_preview": turn.reply_preview,
        "tool_call_count": turn.tool_call_count,
        "files": [dict(item) for item in turn.files],
        **({"files_incomplete": True} if turn.files_incomplete else {}),
        "created_at": turn.created_at,
    }


def _not_found(session_id: str) -> SnowError:
    return SnowError(
        "session_not_found",
        f"Built-in agent session {session_id} does not exist.",
        next_steps=(
            "Run 'snow-agent agent sessions list' to see saved sessions.",
        ),
        details={"session_id": session_id},
    )


# ---- CLI-facing operations --------------------------------------------------------


def agent_sessions_list(
    *, cwd: str | None = None, limit: Any = 20, cursor: str | None = None
) -> dict[str, Any]:
    """One page of saved built-in agent sessions (offline, read-only)."""
    page_size = _limit_value(limit, low=1, high=100, flag="--limit")
    store = SessionStore()
    live = agent_live.discover(cwd)
    limit = page_size or 20
    result = store.list_sessions(cwd=cwd, limit=limit, cursor=cursor)
    rows = {(item.updated_at, item.seq): session_to_public_dict(item)
            for item in result["sessions"]}
    target = str(Path(cwd).resolve()) if cwd is not None else None
    boundary = decode_cursor(cursor, target) if cursor else None
    # First turns have no SQLite seq yet. Use negative tie-breaks so they
    # share the saved listing's keyset cursor without claiming a database row.
    for sid, info in live.items():
        if info.get("title") and not info["turn_count"] and store.get_session_meta(sid) is None:
            key = (info["created_at"], -1 - (int(sid[2:], 16) >> 1))
            if not boundary or key < boundary:
                rows[key] = _unsaved(info)
    keys = sorted(rows, reverse=True)
    pagination = result["pagination"]
    if len(keys) > limit:
        pagination.update(has_more=True, next_cursor=encode_cursor(*keys[limit - 1], target))
    sessions = [rows[key] for key in keys[:limit]]
    for row in sessions:
        if info := live.get(row["session_id"]):
            row.update(active=True, live=info["live"], tool=info["tool"], queued=info["queued"])
    return {"sessions": sessions, "pagination": pagination}


def _unsaved(info: dict) -> dict:
    progress = info.get("unfinished") or {}
    return dict(
        info, active=True, message_count=0, title=info.get("title") or info["session_id"],
        summary=derive_session_summary(
            info.get("preview") or progress.get("reply_preview"), progress.get("files")
        ), updated_at=info["created_at"],
    )


def agent_sessions_show(
    session_id: str,
    *,
    include_messages: bool = False,
    limit: Any = None,
) -> dict[str, Any]:
    """One session's stored turns (and optionally its neutral messages)."""
    validate_session_id(session_id)
    page = _limit_value(limit, low=1, high=500, flag="--limit")
    store = SessionStore()
    info = agent_live.status(session_id, preview=True)
    if info and not info["turn_count"] and store.get_session_meta(session_id) is None:
        return {"session": _unsaved(info), "turns": [],
                **({"unfinished": info["unfinished"]} if info.get("unfinished") else {}),
                **({"messages": []} if include_messages else {})}
    result = store.show_session(
        session_id, include_messages=include_messages, limit=page
    )
    payload: dict[str, Any] = {
        "session": session_to_public_dict(result["session"]),
        "turns": [turn_to_public_dict(turn) for turn in result["turns"]],
    }
    if info:
        payload["session"].update(live=info["live"], tool=info["tool"], queued=info["queued"],
                                  preview=info["preview"])
    if "unfinished" in result:
        progress = result["unfinished"]
        if progress["state"] == "running" and (
            not result["session"].active or (info and info["live"] == "paused")
        ):
            progress["state"] = "interrupted"
        payload["unfinished"] = progress
    if "recovery" in result:
        payload["recovery"] = result["recovery"]
    if include_messages:
        payload["messages"] = list(result["messages"])
    return payload


def agent_sessions_delete(session_id: str) -> dict[str, Any]:
    """Delete one saved session under its exclusive lock."""
    validate_session_id(session_id)
    return SessionStore().delete_session(session_id)


# ---- open / resume coordination -----------------------------------------------------


@dataclass(frozen=True)
class OpenedSession:
    """Everything a frontend needs to run inside one open session."""

    store: SessionStore
    controller: SessionPersistenceController
    session_id: str
    cwd: str
    entry: Any
    thinking: ThinkingChoice | None
    persisted: bool
    resumed: bool
    messages: tuple[NeutralMessage, ...]
    turns: tuple[ReplayTurn, ...]
    total_turns: int
    model_fallback_from: str | None = None
    notes: tuple[str, ...] = field(default=())
    worktree: WorktreeContext | None = None
    unfinished: UnfinishedTurn | None = None


def _validated_thinking(entry: Any, thinking: ThinkingChoice | None) -> ThinkingChoice | None:
    """Keep a restored thinking choice only when the model still offers it."""
    if thinking is None:
        return None
    if any(choice == thinking for choice in thinking_choices(entry)):
        return thinking
    return None


def remember_model_selection(
    config_path: str | Path,
    model_id: str,
    thinking: ThinkingChoice | None = None,
) -> Path:
    """Write ``default_model`` and ``default_thinking`` for the next new session.

    Other top-level keys stay. Validation runs before the atomic replace,
    so an unknown id leaves the file untouched.
    """
    if not isinstance(model_id, str) or not model_id or _CONTROL_RE.search(model_id):
        raise SnowError(
            "invalid_arguments",
            "The model id to remember must be a non-empty string.",
            next_steps=("Pass a selection id from 'snow-agent agent models'.",),
        )
    path = Path(config_path)
    with locked_yaml(path, MODELS_LOCK_FILENAME):
        if not path.is_file():
            raise SnowError(
                "model_config_missing",
                f"No model configuration file found at {path}.",
                next_steps=("Configure a provider, then switch the model again.",),
                details={"config_path": str(path)},
            )
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as err:
            raise _invalid(
                path,
                f"The model configuration file {path} could not be parsed.",
                "Fix the YAML, then switch the model again.",
            ) from err
        if not isinstance(loaded, dict):
            raise _invalid(
                path,
                f"The model configuration {path} must be a YAML mapping.",
                "Restructure the file around top-level 'models' and 'providers' lists.",
            )
        ordered: dict[str, Any] = {"default_model": model_id}
        if thinking is not None:
            ordered["default_thinking"] = _thinking_document(thinking)
        for key, value in loaded.items():
            if key not in ("default_model", "default_thinking"):
                ordered[key] = value
        text = yaml.safe_dump(
            ordered, sort_keys=False, allow_unicode=True, default_flow_style=False
        )
        _parse_document(text, path)
        atomic_write_yaml(path, text)
    log_event(
        "agent_models_default_saved",
        config_path=str(path),
        model=model_id,
        thinking=None if thinking is None else thinking.kind,
    )
    return path


def _thinking_document(thinking: ThinkingChoice) -> dict[str, Any]:
    doc: dict[str, Any] = {"kind": thinking.kind}
    if thinking.kind == "effort":
        doc["effort"] = thinking.effort
    elif thinking.kind == "toggle":
        doc["enabled"] = bool(thinking.enabled)
    elif thinking.kind == "budget":
        doc["budget_tokens"] = thinking.budget_tokens
    return doc


def _resolve_entry(
    config: ModelsConfig, model_id: str | None, meta: SessionRecord
) -> tuple[Any, ThinkingChoice | None, str | None]:
    """Model + thinking for a resumed session, with the documented fallbacks."""
    if model_id:
        entry = select_model(config, model_id)
        thinking = meta.thinking if entry.id == meta.model_id else None
        return entry, _validated_thinking(entry, thinking), None
    entry = next((item for item in config.entries if item.id == meta.model_id), None)
    if entry is not None:
        return entry, _validated_thinking(entry, meta.thinking), None
    # The session's model is gone from models.yaml: fall back to the current
    # default and tell the user the history kept its model context.
    fallback_entry = select_model(config, None)
    return fallback_entry, None, meta.model_id


def _cwd_mismatch(session_id: str, bound: str, requested: str) -> SnowError:
    return SnowError(
        "session_cwd_mismatch",
        f"Built-in agent session {session_id} is bound to workspace {bound}.",
        next_steps=(
            f"Omit --cwd to open the session in {bound!r}, or run"
            f" 'snow-agent agent chat --session {session_id}'.",
            "Omit --session to start a new session in the current workspace.",
        ),
        details={"session_id": session_id, "bound_cwd": bound, "requested_cwd": requested},
    )


def _worktree_missing(session_id: str, ctx: WorktreeContext, cwd: str) -> SnowError:
    return SnowError(
        "worktree_missing",
        f"The session's managed worktree {ctx.name!r} at {ctx.worktree_path}"
        f" (branch {ctx.branch!r}, origin {ctx.origin_repo_root}) is missing or"
        " no longer a valid git worktree.",
        next_steps=(
            f"Recreate it with 'snow agent chat --worktree {ctx.name}' from"
            f" {ctx.origin_repo_root}, or start a new session.",
        ),
        details={
            "session_id": session_id,
            "name": ctx.name,
            "worktree_path": str(ctx.worktree_path),
            "branch": ctx.branch,
            "origin_repo_root": str(ctx.origin_repo_root),
            "cwd": cwd,
        },
    )


def _restore_worktree_context(meta: SessionRecord, workspace: Path) -> WorktreeContext | None:
    if meta.worktree is None:
        return None
    try:
        ctx = WorktreeContext.from_dict(meta.worktree)
    except ValueError as err:
        raise SnowError(
            "session_corrupt",
            f"Stored worktree metadata for session {meta.session_id} is invalid: {err}",
            details={"session_id": meta.session_id},
        ) from err
    if (
        fs.is_symlink_or_junction(ctx.worktree_path)
        or fs.is_symlink_or_junction(workspace)
        or not workspace.is_dir()
        or not ctx.worktree_path.is_dir()
    ):
        raise _worktree_missing(meta.session_id, ctx, meta.cwd)
    resolved_wt = ctx.worktree_path.resolve()
    resolved_origin = ctx.origin_repo_root.resolve()
    if resolved_wt == resolved_origin:
        raise _worktree_missing(meta.session_id, ctx, meta.cwd)
    try:
        repo = detect_git_repo(workspace)
    except SnowError as err:
        if err.code == "worktree_not_git":
            raise _worktree_missing(meta.session_id, ctx, meta.cwd) from err
        raise
    if repo.common_dir != ctx.common_dir.resolve() or repo.repo_root != resolved_wt:
        raise _worktree_missing(meta.session_id, ctx, meta.cwd)
    return ctx


def _bind_owner_best_effort(
    base_dir: Path,
    wt: WorktreeContext | None,
    owner_id: str | None,
    *,
    expected_owner: str | None = None,
) -> None:
    if wt is None or not wt.managed:
        return
    try:
        meta = find_worktree_by_path(wt.worktree_path, config_dir=base_dir)
        if meta is None:
            return
        if owner_id is None and expected_owner is not None and meta.owner_id != expected_owner:
            return
        bind_worktree_owner(meta, owner_id, config_dir=base_dir)
    except (SnowError, OSError):
        pass


def open_or_resume_session(
    *,
    config: ModelsConfig,
    model_id: str | None,
    cwd: str | None,
    session_id: str | None,
    continue_latest: bool,
    mode: str,
    reasoning: str | None = None,
    store: SessionStore | None = None,
    worktree: WorktreeContext | None = None,
) -> OpenedSession:
    """Resolve --session / --continue into one locked, loaded session context.

    New sessions stay entirely in memory (no store row, no lock file) until
    their first input (or immediately take a session lock when
    opened inside a managed worktree so removal checks detect occupancy);
    resumed sessions take the exclusive lock before any history is read and
    release it again on every failure path.
    """
    if session_id and continue_latest:
        raise SnowError(
            "invalid_arguments",
            "Specify at most one of --continue or --session.",
            next_steps=(
                "Use --continue for the workspace's latest session, or"
                " --session ID for one specific session.",
            ),
        )
    effective_store = store if store is not None else SessionStore()
    fallback: str | None = None
    resolved_worktree: WorktreeContext | None = worktree
    if session_id:
        validate_session_id(session_id)
        meta = effective_store.get_session_meta(session_id)
        if meta is None:
            raise _not_found(session_id)
        if cwd is not None:
            requested = str(Path(cwd).resolve())
            if not fs.same_path(requested, meta.cwd):
                raise _cwd_mismatch(session_id, meta.cwd, requested)
            workspace = Path(requested)
        else:
            workspace = Path(meta.cwd)
        if meta.worktree is not None:
            resolved_worktree = _restore_worktree_context(meta, workspace)
        elif not workspace.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"The session's workspace {meta.cwd} no longer exists on"
                " disk.",
                next_steps=(
                    "Recreate the directory, or run"
                    " 'snow-agent agent sessions list' to pick another"
                    " session.",
                ),
                details={"session_id": session_id, "cwd": meta.cwd},
            )
        else:
            resolved_worktree = None
        entry, thinking, fallback = _resolve_entry(config, model_id, meta)
    elif continue_latest:
        workspace = (
            Path(cwd) if cwd is not None else Path(os.getcwd())
        ).resolve()
        meta = effective_store.latest_session_for_cwd(str(workspace))
        if meta is None:
            raise SnowError(
                "session_not_found",
                f"No saved agent session found for workspace {workspace}.",
                next_steps=(
                    "Start a new session without --continue.",
                    "Run 'snow-agent agent sessions list' to see sessions in"
                    " other workspaces.",
                ),
                details={"cwd": str(workspace)},
            )
        session_id = meta.session_id
        if meta.worktree is not None:
            resolved_worktree = _restore_worktree_context(meta, workspace)
        entry, thinking, fallback = _resolve_entry(config, model_id, meta)
    else:
        entry = select_model(config, model_id)
        workspace = (
            Path(cwd) if cwd is not None else Path(os.getcwd())
        ).resolve()
        if not workspace.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {workspace} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        session_id = new_session_id()
        meta = None
        thinking = config.saved_thinking if entry.id == config.default_id else None

    if reasoning is not None:
        thinking = select_reasoning(entry, reasoning)

    lock: SessionLock | None = None
    loaded: LoadedSession | None = None
    if meta is not None:
        lock = SessionLock(session_id, base_dir=effective_store.base_dir)
        try:
            lock.acquire(mode=mode)
            loaded = effective_store.load_session(session_id, include_turns=mode == "chat")
            if loaded.pending is not None and (entry.id != loaded.model_id or fallback):
                raise SnowError(
                    "model_recovery_pending",
                    "The pending request requires the session's original model.",
                    next_steps=(
                        f"Restore model {loaded.model_id!r} in models.yaml and reopen the session.",
                    ),
                    details={"session_id": session_id, "model_id": loaded.model_id},
                )
        except BaseException:
            lock.release()
            raise
    elif resolved_worktree is not None and resolved_worktree.managed:
        lock = SessionLock(session_id, base_dir=effective_store.base_dir).acquire(mode=mode)
        _bind_owner_best_effort(effective_store.base_dir, resolved_worktree, session_id)
    controller = SessionPersistenceController(
        store=effective_store,
        session_id=session_id,
        cwd=str(workspace),
        entry=entry,
        thinking=thinking,
        lock=lock,
        persisted=meta is not None,
        mode=mode,
        loaded=loaded,
        model_fallback_from=fallback,
        worktree=resolved_worktree,
    )
    notes: tuple[str, ...] = ()
    if fallback:
        notes = (
            f"model '{fallback}' is no longer configured; using"
            f" '{entry.id}' (history preserved).",
        )
    return OpenedSession(
        store=effective_store,
        controller=controller,
        session_id=session_id,
        cwd=str(workspace),
        entry=entry,
        thinking=thinking,
        persisted=meta is not None,
        resumed=meta is not None,
        messages=loaded.messages if loaded is not None else (),
        turns=loaded.turns if loaded is not None else (),
        total_turns=loaded.turn_count if loaded is not None else 0,
        model_fallback_from=fallback,
        notes=notes,
        worktree=resolved_worktree,
        unfinished=controller.unfinished,
    )


class SessionPersistenceController:
    """One open session's persistence lifecycle: lock, commits, switches.

    The controller owns the exclusive lock for the session it fronts. A new
    session takes its lock lazily at the first input; switching to a
    fresh session (``/new`` and ``/clear``) releases the old lock and leaves
    the stored session untouched on disk.
    """

    def __init__(
        self,
        *,
        store: SessionStore,
        session_id: str,
        cwd: str,
        entry: Any,
        thinking: ThinkingChoice | None,
        lock: SessionLock | None,
        persisted: bool,
        mode: str,
        loaded: LoadedSession | None = None,
        model_fallback_from: str | None = None,
        worktree: WorktreeContext | None = None,
    ) -> None:
        self.store = store
        self.session_id = session_id
        self.cwd = cwd
        self.worktree: WorktreeContext | None = worktree
        self.entry = entry
        self.thinking = thinking
        self.lock = lock
        self.persisted = persisted
        self.mode = mode
        self.turn_count = loaded.turn_count if loaded is not None else 0
        self.model_fallback_from = model_fallback_from
        self._persisted_count = len(loaded.messages) if loaded is not None else 0
        self._closed = False
        self._journal: TurnJournal | None = None
        self._buddy_positions: list[tuple[int, int]] = []
        self.checkpoint = loaded.checkpoint if loaded is not None else None
        self.title = (loaded.title or session_id) if loaded else ""
        self.unfinished = loaded.unfinished if loaded else None
        if self.unfinished and self.unfinished.state == "running":
            # We own the exclusive lock. The previous writer did not finish.
            self.unfinished = replace(self.unfinished, state="interrupted")
        self.pending = self.unfinished.request if self.unfinished else (
            loaded.pending if loaded else None
        )
        self._pending_from_disk = self.pending is not None
        self.preserve_pending_on_cancel = False

    def _worktree_dict(self) -> dict[str, Any] | None:
        return self.worktree.to_dict() if self.worktree is not None else None

    @property
    def message_count(self) -> int:
        """Committed main-chat boundary, excluding the running turn."""
        return self._persisted_count

    # ---- per-turn persistence ------------------------------------------------------

    def save_checkpoint(self, session, checkpoint: Checkpoint) -> None:
        if self.pending and self.pending.recovery is not None:
            self.require_no_pending()
        history = session.conversation_history
        if self.lock is None or self._closed or len(history) != self._persisted_count:
            raise SnowError("session_persist_failed", "The session is no longer synchronized.")
        self.store.save_checkpoint(self.session_id, checkpoint, history)
        self.checkpoint = checkpoint

    def _ensure_lock(self) -> None:
        if self._closed:
            raise SnowError("session_persist_failed", "The session is closed.")
        if self.lock is None:
            self.lock = SessionLock(self.session_id, base_dir=self.store.base_dir).acquire(
                mode=self.mode
            )

    def start_turn(self, text: str, model_text: str | None, mode: str, owner: str) -> None:
        """Make the accepted input recoverable before announcing TurnStarted."""
        self.require_no_pending()
        self.save_unfinished(PendingRequest(
            None, (neutral_user_message(model_text or text),), (), text, mode, owner,
        ))

    def save_unfinished(
        self, request: PendingRequest, state: str = "running", error_code: str | None = None,
    ) -> None:
        record = UnfinishedTurn(state, request, self.entry.id, self.thinking, error_code)
        try:
            self._ensure_lock()
            self.store.save_unfinished_turn(
                self.session_id, cwd=self.cwd, worktree=self._worktree_dict(), unfinished=record,
            )
        except (OSError, sqlite3.Error) as err:
            raise SnowError(
                "session_persist_failed", "The unfinished turn could not be saved.",
                details={"session_id": self.session_id},
            ) from err
        self.title = self.title or derive_session_title(request.user_text) or self.session_id
        self.unfinished = record
        self.pending = None if state == "running" else request
        self._pending_from_disk = False
        self.persisted = True

    def stop_unfinished(self, state: str, error_code: str | None = None) -> None:
        if self.unfinished is None or self.unfinished.state != "running":
            return
        try:
            self.save_unfinished(self.unfinished.request, state, error_code)
        except SnowError as err:
            # A second disk error must not mask the original failure or let
            # the next input overwrite the last durable boundary.
            self.unfinished = replace(self.unfinished, state=state, error_code=error_code)
            self.pending = self.unfinished.request
            log_event("agent_unfinished_save_failed", session_id=self.session_id, code=err.code)

    def save_pending(self, pending: PendingRequest | None) -> None:
        if pending is None and self.pending and self.pending.recovery is not None:
            self.save_unfinished(replace(self.pending, recovery=None), "limit_cancelled")
            return
        try:
            self._ensure_lock()
            if pending is None:
                self.persisted = self.store.discard_unfinished_turn(self.session_id)
                if not self.persisted:
                    self.title = ""
            else:
                self.store.save_pending_request(
                    self.session_id, self.cwd, self.entry.id, self.thinking, pending,
                    worktree=self._worktree_dict(),
                )
                self.persisted = True
        except (OSError, sqlite3.Error) as err:
            raise SnowError(
                "session_persist_failed", "The model request recovery state could not be saved.",
                details={"session_id": self.session_id},
            ) from err
        self.unfinished = None
        self.pending = pending
        self._pending_from_disk = False

    def save_buddy_turn(
        self, name: str, turn: BuddyTurn, *, question: str | None, reply: str,
        model_id: str, thinking: ThinkingChoice | None, live_count: int,
    ) -> None:
        self._ensure_lock()
        event_id = append_buddy_turn(
            self.store, self.session_id, self.cwd, self.entry.id, self.thinking,
            name=name, turn=turn, question=question, reply=reply,
            model_id=model_id, thinking=thinking,
        )
        # A completed side answer can appear while a main request is still
        # streaming. Bind it inside that turn only if the turn later commits.
        if live_count > self._persisted_count:
            self._buddy_positions.append((live_count - self._persisted_count, event_id))
        self.persisted = True
        self.title = self.title or derive_session_title(question or "") or self.session_id

    def require_no_pending(self) -> None:
        if self.pending is not None:
            recovery = self.pending.recovery
            raise SnowError(
                "model_recovery_pending",
                recovery.reason + "." if recovery else "The session has an unfinished turn.",
                next_steps=(
                    "Use /retry or /retry cancel in chat, or run"
                    f" 'snow-agent agent run --session {self.session_id}' to continue.",
                ),
                details={
                    "session_id": self.session_id,
                    **({"recovery": recovery.public()} if recovery else {}),
                },
            )

    async def run_turn(
        self, session: Any, text: str, api_key: str, *, model_text: str | None = None,
        resume: bool = False, initial_notifications: tuple[Any, ...] = (),
        owner: str = "turn",
    ) -> AsyncIterator[TurnEvent]:
        self._buddy_positions.clear()
        if not resume:
            self.require_no_pending()
        pending = self.pending if resume else None
        if pending is not None and pending.mode == "plan" and self.mode != "chat":
            raise SnowError(
                "model_recovery_pending", "This pending request requires interactive Plan mode.",
                next_steps=(f"Use 'snow-agent agent chat --session {self.session_id}'.",),
                details={"session_id": self.session_id,
                         **({"recovery": pending.recovery.public()} if pending.recovery else {})},
            )
        kwargs: dict[str, Any] = {}
        if pending is None and self.unfinished is None:
            self.start_turn(text, model_text, getattr(session, "mode", "auto"), owner)
        if getattr(session, "supports_unfinished_turns", False) is True:
            kwargs["save_unfinished"] = self.save_unfinished
        if initial_notifications:
            kwargs["initial_notifications"] = initial_notifications
        self._journal = None
        if getattr(session, "supports_model_recovery", False) is True:
            self.thinking = session.thinking
            if pending is not None and self._pending_from_disk:
                orphaned = find_orphaned_background_commands(pending.messages)
                if orphaned:
                    notice = neutral_user_message(format_orphaned_background_notice(orphaned))
                    progress = TurnProgress(self._persisted_count)
                    progress.resume(pending.messages)
                    notice = replace(notice, progress=progress.close_on_restart())
                    pending = replace(pending, messages=(*pending.messages, notice))
            kwargs.update(
                pending=pending, save_recovery=self.save_pending, display_text=text,
                recovery_owner=owner,
            )
        if getattr(session, "supports_turn_journal", False) is True:
            key_path = self.entry.api_key_path
            self._journal = TurnJournal(
                self.store.base_dir, self.session_id, self.turn_count + 1, self.entry.id,
                EvidencePolicy(api_key, (key_path.name,) if key_path else ()),
            )
            kwargs["journal"] = self._journal
        try:
            async with aclosing(session.run_turn(model_text or text, api_key, **kwargs)) as stream:
                async for event in stream:
                    if self._journal is not None and isinstance(event, (TurnFailed, TurnCancelled)):
                        outcome = "failed" if isinstance(event, TurnFailed) else "cancelled"
                        self._journal.stopped(outcome)
                    if (
                        isinstance(event, TurnCancelled) and self.pending is not None
                        and self.pending.recovery is not None
                        and not self.preserve_pending_on_cancel
                    ):
                        self.save_pending(None)
                    elif isinstance(event, TurnCancelled):
                        self.stop_unfinished("cancelled")
                    elif isinstance(event, TurnFailed):
                        self.stop_unfinished("failed", event.code)
                    yield event
        finally:
            if self._journal is not None:
                self._journal.close()
            self.preserve_pending_on_cancel = False

    def commit_finished_turn(
        self,
        session: Any,
        *,
        user_text: str,
        reply: str,
        files: Any = (),
        files_incomplete: bool = False,
        entry: Any | None = None,
        thinking: ThinkingChoice | None = None,
        transcript: str | None = None,
    ) -> dict[str, Any]:
        """Persist one finished turn's delta; only complete turns call this.

        The delta is the conversation history past everything already
        persisted; sessions without a ``conversation_history`` view (test
        doubles) fall back to the minimal user / final-answer pair.
        """
        use_entry = entry if entry is not None else self.entry
        use_thinking = thinking if thinking is not None else self.thinking
        history = getattr(session, "conversation_history", None)
        if history is None:
            delta = (
                neutral_user_message(user_text),
                NeutralMessage("assistant", (TextPart(reply or ""),)),
            )
        else:
            delta = tuple(history[self._persisted_count :])
            if len(delta) < 2:
                raise SnowError(
                    "session_corrupt",
                    "The finished turn's conversation delta is incomplete.",
                    next_steps=("Retry the task; if it persists, start a new session.",),
                    details={"session_id": self.session_id},
                )
        if self.lock is None:
            self.lock = SessionLock(
                self.session_id, base_dir=self.store.base_dir
            ).acquire(mode=self.mode)
        files_payload = [
            {"path": item.path, "change": item.change}
            if not isinstance(item, dict)
            else dict(item)
            for item in (files or ())
        ]
        checkpoint = getattr(session, "checkpoint", None)
        extra = {}
        if isinstance(checkpoint, Checkpoint) and checkpoint != self.checkpoint:
            extra = {"checkpoint": checkpoint, "history": history}
        if self._buddy_positions:
            extra["buddy_positions"] = tuple(self._buddy_positions)
        result = self.store.commit_turn(
            session_id=self.session_id,
            cwd=self.cwd,
            model_id=use_entry.id,
            thinking=use_thinking,
            user_text=user_text,
            reply=reply,
            files=files_payload,
            **({"files_incomplete": True} if files_incomplete else {}),
            delta_messages=delta,
            transcript=transcript,
            worktree=self._worktree_dict(),
            **extra,
        )
        if self._journal is not None:
            self._journal.committed()
            self._journal = None
        self._buddy_positions.clear()
        if "checkpoint" in extra:
            self.checkpoint = checkpoint
        self.persisted = True
        self.pending = None
        self.unfinished = None
        self.title = self.title or derive_session_title(user_text) or self.session_id
        if history is not None:
            self._persisted_count = len(history)
        self.turn_count = result["turn_count"]
        if self.worktree is not None and self.worktree.managed:
            _bind_owner_best_effort(self.store.base_dir, self.worktree, self.session_id)
        return result

    def sync_model(self, entry: Any, thinking: ThinkingChoice | None) -> None:
        """Persist a model / thinking switch for an already stored session."""
        self.entry = entry
        self.thinking = thinking
        if self.persisted:
            self.store.update_session_model(self.session_id, entry.id, thinking)

    def update_workspace(self, cwd: Path | str, worktree: WorktreeContext | None) -> None:
        """Persist an in-place workspace / worktree switch and track worktree ownership."""
        old_worktree = self.worktree
        resolved_cwd = str(Path(cwd).resolve())
        wt_dict = worktree.to_dict() if worktree is not None else None
        if self.persisted:
            self.store.update_session_workspace(self.session_id, resolved_cwd, wt_dict)
        if worktree is not None and worktree.managed and self.lock is None and not self._closed:
            self.lock = SessionLock(
                self.session_id, base_dir=self.store.base_dir
            ).acquire(mode=self.mode)
        self.cwd = resolved_cwd
        self.worktree = worktree
        if old_worktree is not None and (
            worktree is None or worktree.worktree_path != old_worktree.worktree_path
        ):
            _bind_owner_best_effort(
                self.store.base_dir, old_worktree, None, expected_owner=self.session_id
            )
        if worktree is not None and worktree.managed:
            _bind_owner_best_effort(self.store.base_dir, worktree, self.session_id)

    # ---- session switches ------------------------------------------------------------

    def switch_to_new(
        self,
        *,
        session_id: str | None = None,
        workspace: Path | None = None,
        worktree: WorktreeContext | None = None,
    ) -> None:
        """Bind a fresh unsaved session after its tools and loop are ready."""
        next_id = validate_session_id(session_id) if session_id is not None else new_session_id()
        if not self.persisted:
            _bind_owner_best_effort(
                self.store.base_dir, self.worktree, None, expected_owner=self.session_id
            )
        self._release_lock()
        self.session_id = next_id
        if workspace is not None:
            self.cwd = str(workspace)
        self.worktree = worktree
        if worktree is not None and worktree.managed and not self._closed:
            self.lock = SessionLock(
                self.session_id, base_dir=self.store.base_dir
            ).acquire(mode=self.mode)
            _bind_owner_best_effort(self.store.base_dir, worktree, self.session_id)
        self._pending_from_disk = False
        self.preserve_pending_on_cancel = False
        self.persisted = False
        self.turn_count = 0
        self.checkpoint = None
        self._persisted_count = 0
        self.model_fallback_from = None
        self.pending = None
        self.unfinished = None
        self.title = ""

    def resume_in_place(
        self,
        target_session_id: str,
        *,
        config: ModelsConfig,
        current_workspace: str | Path,
    ) -> OpenedSession:
        """Switch the controller to another stored session (TUI ``/resume``).

        The target is validated, locked and loaded first; only then is the
        old lock released, so a failed resume leaves the current session and
        its lock exactly as they were.
        """
        if target_session_id == self.session_id:
            return self._reopened_view()
        opened = open_or_resume_session(
            config=config,
            model_id=None,
            cwd=str(Path(current_workspace).resolve()),
            session_id=target_session_id,
            continue_latest=False,
            mode=self.mode,
            store=self.store,
        )
        previous_lock = self.lock
        if not self.persisted:
            _bind_owner_best_effort(
                self.store.base_dir, self.worktree, None, expected_owner=self.session_id
            )
        self.lock = opened.controller.lock
        self.session_id = opened.controller.session_id
        self.cwd = opened.cwd
        self.worktree = opened.worktree
        self.persisted = True
        self.turn_count = opened.controller.turn_count
        self._persisted_count = len(opened.messages)
        self.entry = opened.entry
        self.thinking = opened.thinking
        self.model_fallback_from = opened.model_fallback_from
        self.checkpoint = opened.controller.checkpoint
        self.title = opened.controller.title
        self.unfinished = opened.unfinished
        self.pending = opened.controller.pending
        self._pending_from_disk = opened.controller._pending_from_disk
        if previous_lock is not None:
            previous_lock.release()
        return opened

    def _reopened_view(self) -> OpenedSession:
        """A fresh read of the session this controller already holds."""
        loaded = (
            self.store.load_session(self.session_id, include_turns=self.mode == "chat")
            if self.persisted else None
        )
        return OpenedSession(
            store=self.store,
            controller=self,
            session_id=self.session_id,
            cwd=self.cwd,
            entry=self.entry,
            thinking=self.thinking,
            persisted=self.persisted,
            resumed=True,
            messages=loaded.messages if loaded else (),
            turns=loaded.turns if loaded else (),
            total_turns=self.turn_count,
            unfinished=self.unfinished,
            model_fallback_from=None,
            notes=(),
            worktree=self.worktree,
        )

    def close(self) -> None:
        """Release the session lock; safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        if not self.persisted:
            _bind_owner_best_effort(
                self.store.base_dir, self.worktree, None, expected_owner=self.session_id
            )
        self._release_lock()

    def _release_lock(self) -> None:
        if self.lock is not None:
            self.lock.release()
            self.lock = None


def message_public_parts(msg: NeutralMessage) -> list[dict[str, Any]]:
    """The canonical part list of one neutral message, for JSON output."""
    return message_to_public_dict(msg)["parts"]
