"""Background Bash command lifecycle, completion notifications and resume checks.

When a built-in agent ``Bash`` command exceeds its foreground wait window, the
tool hands the running process group and its stream drainers off to one
:class:`BackgroundCommandManager` owned by the session's tools instead of
killing it. The manager watches each running command up to its hard
cap, collects bounded final output when it ends, queues a self-contained
completion notification for the agent loop, and guarantees cleanup on turn
cancellation (only commands spawned by that cancelled turn), session switch
and process exit.

All background state lives strictly in process memory — never persisted to
``agent_sessions.sqlite3`` and never touching the delegated-task store.
Logging records metadata only (command id, exit code, status), never command
text or output.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import platform_proc as pp
from .agent_tool_results import result_json
from .logutil import log_event
from .model_messages import NeutralMessage, TextPart, ToolCallPart, ToolResultPart

#: Hard runtime cap per Bash command (foreground + background combined): 24h.
MAX_BASH_HARD_TIMEOUT_SECONDS = 24 * 3600

#: Maximum finished/terminated background entries kept in memory for UI inspection.
MAX_BACKGROUND_HISTORY = 50

#: Maximum bytes kept for one notification's header/command summary.
_NOTIFICATION_CMD_PREVIEW_CHARS = 1024

#: Poll interval for background watcher threads checking hard deadline & stops.
_WATCH_POLL_SECONDS = 0.05

#: Grace period between SIGTERM and SIGKILL when stopping a background group.
_STOP_GRACE_SECONDS = 1.0

#: Bounded join for stream reader threads after the process exits.
_READER_JOIN_SECONDS = 0.5

#: Marker prefix used in model-facing completion notifications and resume scans.
BG_COMPLETED_HEADER_PREFIX = "[Background Bash Completed: "
#: Marker prefix used in resumed-session notices so a second resume skips them.
BG_ORPHANED_HEADER_PREFIX = "[Background Bash Closed on Restart:"

BackgroundStatus = Literal[
    "running",
    "finished",
    "timed_out",
    "stopped",
    "cancelled",
]


@dataclass(frozen=True)
class BackgroundCommandInfo:
    """Immutable view of one backgrounded Bash command for UIs and events."""

    command_id: str
    command: str
    pid: int
    status: BackgroundStatus
    started_at: float
    backgrounded_at: float
    ended_at: float | None
    foreground_wait_seconds: int
    hard_timeout_seconds: int
    exit_code: int | None = None
    timed_out: bool = False
    truncated: bool = False
    stdout: str = ""
    stderr: str = ""
    note: str | None = None
    duration_ms: int | None = None
    terminated_by_user: bool = False

    def elapsed_ms(self, now: float | None = None) -> int:
        """Total wall-clock milliseconds since the command started."""
        if self.duration_ms is not None and self.status != "running":
            return self.duration_ms
        end = self.ended_at if self.ended_at is not None else (
            time.monotonic() if now is None else now
        )
        return max(0, int((end - self.started_at) * 1000))


@dataclass(frozen=True)
class BackgroundNotification:
    """Self-contained completion record delivered to the model."""

    command_id: str
    command: str
    pid: int
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    truncated: bool
    note: str | None
    duration_ms: int
    terminated_by_user: bool = False
    seq: int = 0


@dataclass(frozen=True)
class SubagentInfo:
    """Immutable view of one running background subagent for UIs and snapshots."""

    run_id: str
    display_id: str
    role: str
    title: str
    started_at: float

    def elapsed_ms(self, now: float | None = None) -> int:
        """Total wall-clock milliseconds since the subagent started."""
        end = time.monotonic() if now is None else now
        return max(0, int((end - self.started_at) * 1000))


def derive_subagent_title(
    title: str | None, task: str | None = None, *, max_chars: int = 80
) -> str:
    """Short single-line label from an explicit title or the first line of ``task``."""
    raw = ""
    if isinstance(title, str) and title.strip():
        raw = " ".join(title.split())
    elif isinstance(task, str) and task.strip():
        for line in task.splitlines():
            collapsed = " ".join(line.split())
            if collapsed:
                raw = collapsed
                break
    if not raw or len(raw) <= max_chars:
        return raw
    return raw[: max(1, max_chars - 1)].rstrip() + "…"


@dataclass(frozen=True)
class SubagentNotification:
    """A child outcome, correlated with the original Subagent tool result."""

    run_id: str
    role: str
    status: str
    result: dict[str, Any]
    seq: int = 0
    display_id: str = ""
    title: str = ""
    duration_ms: int | None = None


BackgroundDelivery = BackgroundNotification | SubagentNotification


def background_delivery_id(notification: BackgroundDelivery) -> str:
    if isinstance(notification, SubagentNotification):
        return notification.run_id
    return notification.command_id


def format_duration_text(duration_ms: int) -> str:
    """Compact human-readable duration for notifications and UI."""
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    seconds = duration_ms / 1000.0
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    total_seconds = int(round(seconds))
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s"


def format_background_notification(notification: BackgroundDelivery) -> str:
    """Format one background completion as a self-contained model message.

    Includes the command id, command text, exit/timeout/truncation status,
    total duration, stdout, stderr and note so the model can understand what
    finished even without recalling earlier turns.
    """
    if isinstance(notification, SubagentNotification):
        header = f"[Background Subagent Completed: {notification.run_id}]"
        data = notification.result.get("data") if isinstance(notification.result, dict) else None
        wt = data.get("worktree") if isinstance(data, dict) else None
        if isinstance(wt, dict) and wt.get("isolated"):
            if wt.get("cleaned") is False:
                summary = (
                    f"Worktree (preserved): {wt.get('path')}"
                    f" (branch: {wt.get('branch')}, dirty={wt.get('dirty')},"
                    f" ahead_commits={wt.get('ahead_commits')})"
                )
            else:
                summary = "Worktree: isolated worktree cleaned (no changes)"
            return f"{header}\n{summary}\n{result_json(notification.result)}"
        return f"{header}\n{result_json(notification.result)}"
    cmd_text = notification.command
    if len(cmd_text) > _NOTIFICATION_CMD_PREVIEW_CHARS:
        cmd_text = cmd_text[: _NOTIFICATION_CMD_PREVIEW_CHARS - 3] + "..."
    duration = format_duration_text(notification.duration_ms)
    if notification.timed_out:
        status = f"timed out (hard limit reached, exit_code={notification.exit_code})"
    elif notification.terminated_by_user:
        status = f"stopped by user (exit_code={notification.exit_code})"
    elif isinstance(notification.exit_code, int) and notification.exit_code < 0:
        status = (
            f"killed by signal {-notification.exit_code}"
            f" (exit_code={notification.exit_code})"
        )
    else:
        status = f"exit_code={notification.exit_code}"

    lines = [
        f"{BG_COMPLETED_HEADER_PREFIX}{notification.command_id}]",
        f"Command: {cmd_text}",
        f"Status: {status} | Duration: {duration}"
        f" | timed_out={str(notification.timed_out).lower()}"
        f" | truncated={str(notification.truncated).lower()}",
    ]
    if notification.note:
        lines.append(f"Note: {notification.note}")
    lines.append("stdout:")
    lines.append(notification.stdout if notification.stdout else "(empty)")
    lines.append("stderr:")
    lines.append(notification.stderr if notification.stderr else "(empty)")
    return "\n".join(lines)


def find_orphaned_background_commands(
    history: Sequence[NeutralMessage],
) -> tuple[tuple[str, str], ...]:
    """Identify backgrounded Bash commands in persisted history that never finished.

    Scans ``history`` for ``Bash`` tool results carrying ``backgrounded: true``
    and excludes any ``command_id`` that already received a completion
    notification or a prior restart-closure notice in the history. Returns
    ``((command_id, command_text), ...)`` in original start order.
    """
    call_commands: dict[str, str] = {}
    backgrounded: list[tuple[str, str]] = []
    seen_bg_ids: set[str] = set()
    resolved_ids: set[str] = set()

    for message in history:
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.name == "Bash":
                cmd = ""
                if isinstance(part.arguments, dict):
                    raw = part.arguments.get("command")
                    if isinstance(raw, str):
                        cmd = raw
                call_commands[part.call_id] = cmd
            elif isinstance(part, ToolResultPart) and part.name == "Bash":
                try:
                    envelope = json.loads(part.content)
                except (TypeError, ValueError):
                    continue
                if not isinstance(envelope, dict) or not envelope.get("ok"):
                    continue
                data = envelope.get("data")
                if not isinstance(data, dict) or not data.get("backgrounded"):
                    continue
                cmd_id = data.get("command_id")
                if isinstance(cmd_id, str) and cmd_id and cmd_id not in seen_bg_ids:
                    seen_bg_ids.add(cmd_id)
                    backgrounded.append((cmd_id, call_commands.get(part.call_id, "")))
            elif isinstance(part, TextPart) and message.role == "user":
                text = part.text
                if BG_COMPLETED_HEADER_PREFIX in text:
                    for line in text.splitlines():
                        if line.startswith(BG_COMPLETED_HEADER_PREFIX) and line.endswith("]"):
                            cid = line[len(BG_COMPLETED_HEADER_PREFIX) : -1].strip()
                            if cid:
                                resolved_ids.add(cid)
                if BG_ORPHANED_HEADER_PREFIX in text:
                    for line in text.splitlines():
                        if line.startswith(BG_ORPHANED_HEADER_PREFIX) and line.endswith("]"):
                            body = line[len(BG_ORPHANED_HEADER_PREFIX) : -1]
                            for token in body.split(","):
                                cid = token.strip()
                                if cid:
                                    resolved_ids.add(cid)

    return tuple((cid, cmd) for cid, cmd in backgrounded if cid not in resolved_ids)


def format_orphaned_background_notice(
    orphaned: Sequence[tuple[str, str]],
) -> str:
    """Format a clear notice informing the model that prior bg commands are gone."""
    ids = ", ".join(cid for cid, _ in orphaned)
    lines = [
        f"{BG_ORPHANED_HEADER_PREFIX} {ids}]",
        "This session was resumed in a new process. Background Bash commands"
        " do not survive across processes; the following command(s) from the"
        " earlier process no longer exist and will NEVER produce a completion"
        " notification:",
    ]
    for cid, cmd in orphaned:
        preview = " ".join(cmd.split())
        if len(preview) > 200:
            preview = preview[:197] + "..."
        lines.append(f"- {cid}: `{preview}`" if preview else f"- {cid}")
    lines.append(
        "Do NOT wait for, poll, or expect notifications from these commands."
        " Re-run them with Bash if you still need their results."
    )
    return "\n".join(lines)


class _RunningCommand:
    """Mutable runtime state of one live backgrounded command."""

    def __init__(
        self,
        *,
        command_id: str,
        command: str,
        proc: subprocess.Popen[bytes],
        out_buffer: Any,
        err_buffer: Any,
        readers: list[threading.Thread],
        stop_readers: threading.Event,
        started_at: float,
        backgrounded_at: float,
        foreground_wait_seconds: int,
        hard_timeout_seconds: int,
        from_handoff: bool = False,
        owner_turn_token: object | None,
        build_envelope: Callable[..., dict[str, Any]],
        terminate_survivors: Callable[[subprocess.Popen[bytes]], str | None],
        reap_child: Callable[[subprocess.Popen[bytes]], None],
    ) -> None:
        self.command_id = command_id
        self.command = command
        self.proc = proc
        self.out_buffer = out_buffer
        self.err_buffer = err_buffer
        self.readers = readers
        self.stop_readers = stop_readers
        self.started_at = started_at
        self.backgrounded_at = backgrounded_at
        self.foreground_wait_seconds = foreground_wait_seconds
        self.hard_timeout_seconds = hard_timeout_seconds
        self.from_handoff = from_handoff
        origin = backgrounded_at if from_handoff else started_at
        self.hard_deadline = origin + hard_timeout_seconds
        self.owner_turn_token = owner_turn_token
        self.build_envelope = build_envelope
        self.terminate_survivors = terminate_survivors
        self.reap_child = reap_child
        self.done_event = threading.Event()
        self.terminate_reason: str | None = None  # "user" | "model" | "turn_cancelled" | "shutdown"
        self.suppress_notification = False
        self.watcher: threading.Thread | None = None

    def snapshot_live(self, *, include_output: bool = True) -> BackgroundCommandInfo:
        stdout = ""
        stderr = ""
        truncated = False
        if include_output:
            data = self.build_envelope(
                self.proc,
                self.out_buffer,
                self.err_buffer,
                timed_out=False,
                timeout=self.hard_timeout_seconds,
                include_exit=False,
            )
            stdout = str(data.get("stdout", ""))
            stderr = str(data.get("stderr", ""))
            truncated = bool(data.get("truncated", False))
        return BackgroundCommandInfo(
            command_id=self.command_id,
            command=self.command,
            pid=self.proc.pid,
            status="running",
            started_at=self.started_at,
            backgrounded_at=self.backgrounded_at,
            ended_at=None,
            foreground_wait_seconds=self.foreground_wait_seconds,
            hard_timeout_seconds=self.hard_timeout_seconds,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
        )


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGTERM the process group, wait briefly, then SIGKILL hold-outs."""
    with contextlib.suppress(OSError):
        pp.signal_group(proc, pp.STOP_TERM)
    try:
        proc.wait(timeout=_STOP_GRACE_SECONDS)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass
    with contextlib.suppress(OSError):
        pp.signal_group(proc, pp.STOP_KILL)
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=_STOP_GRACE_SECONDS)


class BackgroundCommandManager:
    """Own Bash processes and the shared Bash and subagent delivery queue."""

    def __init__(self, *, seq_provider: Callable[[], int] | None = None) -> None:
        self._lock = threading.Lock()
        self._seq_provider = seq_provider
        self._local_seq = 0
        self._next_num = 1
        self._next_sub_num = 1
        self._running: dict[str, _RunningCommand] = {}
        self._finished: deque[BackgroundCommandInfo] = deque(maxlen=MAX_BACKGROUND_HISTORY)
        self._subagents: dict[str, SubagentInfo] = {}
        self._pending_deliveries: deque[BackgroundDelivery] = deque()
        self._in_flight: dict[object, list[BackgroundDelivery]] = {}
        self._subscribers: list[Callable[[str, Any], None]] = []
        self._async_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def bind_seq_provider(self, provider: Callable[[], int]) -> None:
        """Share one monotonic arrival-order clock with :class:`SessionInbox`."""
        with self._lock:
            self._seq_provider = provider

    def _next_seq(self) -> int:
        provider = self._seq_provider
        if provider is not None:
            return int(provider())
        self._local_seq += 1
        return self._local_seq

    # ---- registration & lifecycle ------------------------------------------------

    def register(
        self,
        *,
        command: str,
        proc: subprocess.Popen[bytes],
        out_buffer: Any,
        err_buffer: Any,
        readers: list[threading.Thread],
        stop_readers: threading.Event,
        started_at: float,
        foreground_wait_seconds: int,
        hard_timeout_seconds: int,
        from_handoff: bool = False,
        owner_turn_token: object | None,
        build_envelope: Callable[..., dict[str, Any]],
        terminate_survivors: Callable[[subprocess.Popen[bytes]], str | None],
        reap_child: Callable[[subprocess.Popen[bytes]], None],
    ) -> BackgroundCommandInfo:
        """Adopt a running process group that exceeded its foreground wait."""
        now = time.monotonic()
        with self._lock:
            cmd_id = f"bg-{self._next_num}"
            self._next_num += 1
            entry = _RunningCommand(
                command_id=cmd_id,
                command=command,
                proc=proc,
                out_buffer=out_buffer,
                err_buffer=err_buffer,
                readers=readers,
                stop_readers=stop_readers,
                started_at=started_at,
                backgrounded_at=now,
                foreground_wait_seconds=foreground_wait_seconds,
                hard_timeout_seconds=hard_timeout_seconds,
                from_handoff=from_handoff,
                owner_turn_token=owner_turn_token,
                build_envelope=build_envelope,
                terminate_survivors=terminate_survivors,
                reap_child=reap_child,
            )
            self._running[cmd_id] = entry
            info = entry.snapshot_live(include_output=True)
            watcher = threading.Thread(
                target=self._watch, args=(entry,), daemon=True, name=f"snow-{cmd_id}"
            )
            entry.watcher = watcher
            watcher.start()
        log_event("agent_bg_started", command_id=cmd_id, pid=proc.pid)
        self._notify_subscribers("started", info)
        return info

    def _watch(self, entry: _RunningCommand) -> None:
        """Wait until ``entry.proc`` ends or reaches its deadline."""
        proc = entry.proc
        timed_out = False
        try:
            while True:
                if proc.poll() is not None:
                    break
                remaining = entry.hard_deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _kill_process_group(proc)
                    break
                try:
                    proc.wait(timeout=min(_WATCH_POLL_SECONDS, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            cleanup_note = entry.terminate_survivors(proc)
            entry.reap_child(proc)
            for reader in entry.readers:
                reader.join(timeout=_READER_JOIN_SECONDS)
            if any(reader.is_alive() for reader in entry.readers):
                entry.stop_readers.set()
                for reader in entry.readers:
                    reader.join(timeout=_READER_JOIN_SECONDS)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            self._finalize(entry, timed_out=timed_out, cleanup_note=cleanup_note)

    def _finalize(
        self, entry: _RunningCommand, *, timed_out: bool, cleanup_note: str | None
    ) -> None:
        ended_at = time.monotonic()
        duration_ms = max(0, int((ended_at - entry.started_at) * 1000))
        with self._lock:
            terminate_reason = entry.terminate_reason
            suppress = entry.suppress_notification
            effective_timed_out = timed_out and terminate_reason is None
            data = entry.build_envelope(
                entry.proc,
                entry.out_buffer,
                entry.err_buffer,
                timed_out=effective_timed_out,
                timeout=entry.hard_timeout_seconds,
                hard_limit=True,
                cleanup_note=cleanup_note if terminate_reason is None else None,
            )
            note_parts: list[str] = []
            if effective_timed_out and entry.from_handoff:
                note_parts.append(
                    f"Background time limit of {entry.hard_timeout_seconds}s reached."
                    " If still needed, rerun with a longer background_timeout in seconds."
                )
            if data.get("note"):
                note_parts.append(str(data["note"]))
            terminated_by_user = terminate_reason == "user"
            if terminated_by_user:
                note_parts.append("The command was stopped by the user.")
            elif terminate_reason == "model":
                note_parts.append("The command was stopped by the agent.")
            elif terminate_reason == "turn_cancelled":
                note_parts.append("The command was terminated because its turn was cancelled.")
            elif terminate_reason == "shutdown":
                note_parts.append("The command was terminated on session close.")
            note = " ".join(note_parts) if note_parts else None

            if terminate_reason == "turn_cancelled":
                status: BackgroundStatus = "cancelled"
            elif terminate_reason in ("user", "model", "shutdown"):
                status = "stopped"
            elif effective_timed_out:
                status = "timed_out"
            else:
                status = "finished"

            info = BackgroundCommandInfo(
                command_id=entry.command_id,
                command=entry.command,
                pid=entry.proc.pid,
                status=status,
                started_at=entry.started_at,
                backgrounded_at=entry.backgrounded_at,
                ended_at=ended_at,
                foreground_wait_seconds=entry.foreground_wait_seconds,
                hard_timeout_seconds=entry.hard_timeout_seconds,
                exit_code=data.get("exit_code"),
                timed_out=effective_timed_out,
                truncated=bool(data.get("truncated", False)),
                stdout=str(data.get("stdout", "")),
                stderr=str(data.get("stderr", "")),
                note=note,
                duration_ms=duration_ms,
                terminated_by_user=terminated_by_user,
            )

            notification: BackgroundNotification | None = None
            self._running.pop(entry.command_id, None)
            self._finished.appendleft(info)
            if not suppress:
                notification = BackgroundNotification(
                    command_id=info.command_id,
                    command=info.command,
                    pid=info.pid,
                    exit_code=info.exit_code,
                    stdout=info.stdout,
                    stderr=info.stderr,
                    timed_out=info.timed_out,
                    truncated=info.truncated,
                    note=info.note,
                    duration_ms=duration_ms,
                    terminated_by_user=terminated_by_user,
                    seq=self._next_seq(),
                )
                self._pending_deliveries.append(notification)
        entry.done_event.set()
        log_event(
            "agent_bg_finished",
            command_id=info.command_id,
            status=status,
            exit_code=info.exit_code,
            timed_out=info.timed_out,
            duration_ms=duration_ms,
        )
        self._wake_async_waiters()
        if notification is not None:
            self._notify_subscribers("completed", notification)
        else:
            self._notify_subscribers("terminated", info)

    def allocate_subagent_display_id(self) -> str:
        """Allocate the next short per-session label (``sub-1``, ``sub-2``, ...)."""
        with self._lock:
            display_id = f"sub-{self._next_sub_num}"
            self._next_sub_num += 1
            return display_id

    def start_subagent(
        self,
        run_id: str,
        *,
        role: str = "",
        title: str = "",
        display_id: str = "",
        started_at: float | None = None,
    ) -> SubagentInfo:
        now = time.monotonic() if started_at is None else started_at
        with self._lock:
            effective_id = display_id
            if not effective_id:
                if run_id.startswith("sub-") and len(run_id) <= 10:
                    effective_id = run_id
                else:
                    effective_id = f"sub-{self._next_sub_num}"
                    self._next_sub_num += 1
            info = SubagentInfo(
                run_id=run_id,
                display_id=effective_id,
                role=role,
                title=title,
                started_at=now,
            )
            self._subagents[run_id] = info
        self._notify_subscribers("started", info)
        return info

    def finish_subagent(
        self,
        run_id: str,
        role: str,
        status: str,
        result: dict[str, Any],
        *,
        deliver: bool,
        display_id: str = "",
        title: str = "",
        duration_ms: int | None = None,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            prior = self._subagents.pop(run_id, None)
            eff_display_id = display_id or (prior.display_id if prior is not None else "")
            eff_title = title or (prior.title if prior is not None else "")
            eff_duration = duration_ms
            if eff_duration is None and prior is not None:
                eff_duration = prior.elapsed_ms(now)
            notification = SubagentNotification(
                run_id,
                role,
                status,
                result,
                self._next_seq(),
                display_id=eff_display_id,
                title=eff_title,
                duration_ms=eff_duration,
            )
            if deliver:
                self._pending_deliveries.append(notification)
        self._wake_async_waiters()
        if deliver:
            self._notify_subscribers("completed", notification)
        else:
            self._notify_subscribers("changed", None)

    def running_subagents(self) -> tuple[SubagentInfo, ...]:
        """Currently running background subagents in start order."""
        with self._lock:
            return tuple(self._subagents.values())

    @property
    def has_pending_subagent_deliveries(self) -> bool:
        with self._lock:
            return any(isinstance(item, SubagentNotification) for item in self._pending_deliveries)

    # ---- inspection ----------------------------------------------------------------

    @property
    def running_count(self) -> int:
        with self._lock:
            return len(self._running)

    @property
    def has_running(self) -> bool:
        with self._lock:
            return bool(self._running or self._subagents)

    def running_commands(
        self, *, include_output: bool = False
    ) -> tuple[BackgroundCommandInfo, ...]:
        with self._lock:
            entries = list(self._running.values())
        return tuple(entry.snapshot_live(include_output=include_output) for entry in entries)

    def all_commands(self, *, include_output: bool = False) -> tuple[BackgroundCommandInfo, ...]:
        """All commands (running first in start order, then finished newest-first)."""
        with self._lock:
            running_entries = list(self._running.values())
            finished = list(self._finished)
        live = [entry.snapshot_live(include_output=include_output) for entry in running_entries]
        return tuple(live + finished)

    def get_command(
        self, command_id: str, *, include_output: bool = True
    ) -> BackgroundCommandInfo | None:
        with self._lock:
            entry = self._running.get(command_id)
            if entry is None:
                for item in self._finished:
                    if item.command_id == command_id:
                        return item
                return None
        return entry.snapshot_live(include_output=include_output)

    # ---- delivery queue & atomic rollback -----------------------------------------

    @property
    def has_pending_deliveries(self) -> bool:
        with self._lock:
            return bool(self._pending_deliveries)

    def pending_deliveries(self) -> tuple[BackgroundDelivery, ...]:
        with self._lock:
            return tuple(self._pending_deliveries)

    def peek_next_delivery(self) -> BackgroundDelivery | None:
        with self._lock:
            return self._pending_deliveries[0] if self._pending_deliveries else None

    def pop_next_delivery(self) -> BackgroundDelivery | None:
        """Pop the earliest pending notification without binding a turn token yet."""
        with self._lock:
            if not self._pending_deliveries:
                return None
            return self._pending_deliveries.popleft()

    def claim_deliveries(
        self, turn_token: object, notifications: Sequence[BackgroundDelivery]
    ) -> None:
        """Register already-popped notifications as in-flight for ``turn_token``."""
        if not notifications:
            return
        with self._lock:
            bucket = self._in_flight.setdefault(turn_token, [])
            bucket.extend(notifications)

    def take_pending_deliveries(
        self, turn_token: object
    ) -> tuple[BackgroundDelivery, ...]:
        """Atomically move all pending notifications into ``turn_token``'s in-flight set."""
        with self._lock:
            if not self._pending_deliveries:
                return ()
            items = tuple(self._pending_deliveries)
            self._pending_deliveries.clear()
            self._in_flight.setdefault(turn_token, []).extend(items)
            return items

    def commit_deliveries(self, turn_token: object) -> None:
        """Permanently acknowledge notifications delivered in a finished turn."""
        with self._lock:
            self._in_flight.pop(turn_token, None)

    def requeue_deliveries(
        self, turn_token: object
    ) -> tuple[BackgroundDelivery, ...]:
        """Restore rolled-back notifications to the front of the delivery queue."""
        with self._lock:
            rolled = self._in_flight.pop(turn_token, [])
            if rolled:
                for item in reversed(rolled):
                    self._pending_deliveries.appendleft(item)
        if rolled:
            self._wake_async_waiters()
        return tuple(rolled)

    # ---- termination controls ------------------------------------------------------

    def stop_command(
        self, command_id: str, *, by_user: bool = True
    ) -> BackgroundCommandInfo | None:
        """Terminate one running background command; returns its settled info or None."""
        return self._stop_command(command_id, "user" if by_user else "shutdown")

    def stop_for_model(self, command_id: str) -> BackgroundCommandInfo | None:
        """Keep the normal completion notification, including a racing natural exit."""
        return self._stop_command(command_id, "model")

    def _stop_command(self, command_id: str, reason: str) -> BackgroundCommandInfo | None:
        with self._lock:
            entry = self._running.get(command_id)
            if entry is None:
                return None
            if reason == "model" and (entry.terminate_reason or entry.proc.poll() is not None):
                return None
            entry.terminate_reason = reason
            entry.suppress_notification = reason == "shutdown"
        _kill_process_group(entry.proc)
        entry.done_event.wait(timeout=_STOP_GRACE_SECONDS * 3)
        return self.get_command(command_id, include_output=True)

    def terminate_turn(self, turn_token: object) -> tuple[BackgroundCommandInfo, ...]:
        """Terminate ONLY running background commands started by ``turn_token``."""
        with self._lock:
            targets = [
                entry
                for entry in self._running.values()
                if entry.owner_turn_token is turn_token
            ]
            for entry in targets:
                entry.terminate_reason = "turn_cancelled"
                entry.suppress_notification = True
        return self._kill_and_collect(targets)

    def terminate_all(self, *, reset: bool = False) -> tuple[BackgroundCommandInfo, ...]:
        """Terminate EVERY running background command; optionally wipe session state."""
        with self._lock:
            targets = list(self._running.values())
            for entry in targets:
                entry.terminate_reason = "shutdown"
                entry.suppress_notification = True
        settled = self._kill_and_collect(targets)
        if reset:
            with self._lock:
                self._pending_deliveries.clear()
                self._in_flight.clear()
                self._finished.clear()
                self._subagents.clear()
                self._next_num = 1
                self._next_sub_num = 1
            self._notify_subscribers("changed", None)
        return settled

    def _kill_and_collect(
        self, targets: list[_RunningCommand]
    ) -> tuple[BackgroundCommandInfo, ...]:
        if not targets:
            return ()
        for entry in targets:
            with contextlib.suppress(OSError):
                pp.signal_group(entry.proc, pp.STOP_TERM)
        deadline = time.monotonic() + _STOP_GRACE_SECONDS
        for entry in targets:
            remaining = max(0.0, deadline - time.monotonic())
            entry.done_event.wait(timeout=remaining)
        for entry in targets:
            if not entry.done_event.is_set():
                with contextlib.suppress(OSError):
                    pp.signal_group(entry.proc, pp.STOP_KILL)
        for entry in targets:
            entry.done_event.wait(timeout=_STOP_GRACE_SECONDS * 2)
        results: list[BackgroundCommandInfo] = []
        with self._lock:
            finished_by_id = {item.command_id: item for item in self._finished}
        for entry in targets:
            info = finished_by_id.get(entry.command_id)
            if info is not None:
                results.append(info)
            else:
                results.append(entry.snapshot_live(include_output=False))
        return tuple(results)

    # ---- subscriptions & async waiting ---------------------------------------------

    def subscribe(self, callback: Callable[[str, Any], None]) -> Callable[[], None]:
        """Subscribe to lifecycle events (started, completed, terminated, changed)."""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._subscribers.remove(callback)

        return unsubscribe

    def _notify_subscribers(self, event_kind: str, payload: Any) -> None:
        with self._lock:
            callbacks = list(self._subscribers)
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback(event_kind, payload)

    def _wake_async_waiters(self) -> None:
        with self._lock:
            waiters = list(self._async_waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)

    async def wait_for_change(
        self,
        *,
        cancel_event: asyncio.Event | None = None,
        timeout: float | None = None,
    ) -> bool:
        """Wait for a notification, the end of all background work, or cancel/timeout.

        Returns ``True`` when woken by background state change (notification
        available or no work left), ``False`` on cancel or timeout.
        """
        loop = asyncio.get_running_loop()
        woke = asyncio.Event()
        entry = (loop, woke)
        with self._lock:
            if self._pending_deliveries or not (self._running or self._subagents):
                return True
            self._async_waiters.append(entry)
        try:
            wait_task = loop.create_task(woke.wait())
            tasks: set[asyncio.Task[Any]] = {wait_task}
            cancel_task: asyncio.Task[Any] | None = None
            if cancel_event is not None:
                if cancel_event.is_set():
                    wait_task.cancel()
                    await asyncio.gather(wait_task, return_exceptions=True)
                    return False
                cancel_task = loop.create_task(cancel_event.wait())
                tasks.add(cancel_task)
            try:
                done, pending = await asyncio.wait(
                    tasks,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if cancel_task is not None and cancel_task in done:
                return False
            return wait_task in done
        finally:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._async_waiters.remove(entry)


__all__ = [
    "BG_COMPLETED_HEADER_PREFIX",
    "BG_ORPHANED_HEADER_PREFIX",
    "BackgroundCommandInfo",
    "BackgroundCommandManager",
    "BackgroundDelivery",
    "BackgroundNotification",
    "BackgroundStatus",
    "MAX_BACKGROUND_HISTORY",
    "MAX_BASH_HARD_TIMEOUT_SECONDS",
    "SubagentInfo",
    "SubagentNotification",
    "background_delivery_id",
    "derive_subagent_title",
    "find_orphaned_background_commands",
    "format_background_notification",
    "format_duration_text",
    "format_orphaned_background_notice",
]
