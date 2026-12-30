"""Handlers of the ``snow-agent agent sessions`` commands.

Saved built-in agent sessions live in the service layer
(:mod:`snow_agent.core.agent_sessions`); this module reads the parsed
invocation and renders text or JSON. It is a module of its own because
``app.py`` sits close to the per-file size budget. Wording always says
"session" (never "task"): these commands manage the built-in agent's own
conversation history, not delegated tasks.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone

from ..core import services
from .agent import _run_prompt
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _local_moment(value: str | None) -> datetime | None:
    """The local wall-clock moment for a stored UTC timestamp, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # the store records UTC
    return moment.astimezone()


def _format_moment(value: str | None) -> str:
    moment = _local_moment(value)
    return moment.strftime("%m-%d %H:%M") if moment is not None else "--"


def _title_label(session: dict) -> str:
    return session.get("title") or session["session_id"]


def _next_page_command(options: dict, cursor: str) -> str:
    """The full next-page command with this listing's filters kept."""
    words = ["snow-agent", "agent", "sessions", "list", "--cursor", cursor]
    if options.get("--cwd"):
        words += ["--cwd", str(options["--cwd"])]
    return " ".join(words)


def _cmd_agent_sessions_list(parsed: ParsedInvocation) -> int:
    result = services.agent_sessions_list(
        cwd=parsed.options.get("--cwd"),
        limit=parsed.options.get("--limit", 20),
        cursor=parsed.options.get("--cursor"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    sessions = result["sessions"]
    pagination = result.get("pagination") or {}
    if not sessions:
        print("No agent sessions found.")
        print("  next: snow-agent agent chat")
        print("  next: snow-agent agent run 'TEXT'")
        return 0
    for session in sessions:
        marker = "[active] " if session.get("active") else ""
        if session.get("live"):
            marker = f"[{session['live']}] "
        title = _title_label(session)
        line = (
            f"  {session['session_id']}  {_format_moment(session.get('updated_at'))}"
            f"  {session.get('turn_count', 0)} turns  {session.get('model_id')}"
            f"  {marker}{title}"
        )
        print(line)
        print(f"    cwd {session.get('cwd')}")
        if session.get("summary"):
            print(f"    {session['summary']}")
    if pagination.get("next_cursor"):
        command = _next_page_command(parsed.options, pagination["next_cursor"])
        print(f"  next: {command}")
    return 0


def _cmd_agent_sessions_show(parsed: ParsedInvocation) -> int:
    result = services.agent_sessions_show(
        str(parsed.arguments["SESSION_ID"]),
        include_messages=bool(parsed.options.get("--messages")),
        limit=parsed.options.get("--limit"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    session = result["session"]
    print(f"session: {session['session_id']}")
    print(f"title: {_title_label(session)}")
    if session.get("summary"):
        print(f"summary: {session['summary']}")
    print(f"cwd: {session.get('cwd')}")
    print(f"model: {session.get('model_id')}")
    if session.get("thinking"):
        print(f"thinking: {session['thinking'].get('label')}")
    if session.get("live"):
        print(f"live: {session['live']} · {session.get('tool') or session['model_id']}")
        if session.get("preview"):
            _stream(session["preview"] + "\n")
    elif session.get("active"):
        print("active: true (held by another running process)")
    recovery = result.get("recovery")
    if recovery is not None:
        limit = f"{recovery['kind']} ({recovery['state']})"
        deadline = recovery["retry_at"]
        print(f"model request: {limit}" + (f" · retry at {deadline}" if deadline else ""))
    for turn in result.get("turns") or []:
        _print_turn(f"#{turn['turn_no']}", turn)
    unfinished = result.get("unfinished")
    if unfinished:
        label = f"unfinished: {unfinished['state']}"
        if code := unfinished.get("error_code"):
            label += f" [{code}]"
        _print_turn(label, unfinished)
    print(f"created: {_format_moment(session.get('created_at'))}")
    print(f"updated: {_format_moment(session.get('updated_at'))}")
    print(f"  next: snow-agent agent chat --session {session['session_id']}")
    task = "" if recovery is not None or unfinished else " 'TEXT'"
    print(f"  next: snow-agent agent run --session {session['session_id']}{task}")
    return 0


def _print_turn(label: str, turn: dict) -> None:
    info = [label, _format_moment(turn.get("created_at"))]
    if turn.get("updated_at"):
        info.append(f"updated {_format_moment(turn['updated_at'])}")
    if turn.get("model_id"):
        info.append(turn["model_id"])
    info.append(f"{turn.get('tool_call_count', 0)} tool call(s)")
    _stream("  " + "  ".join(info) + "\n")
    _stream(f"    user: {turn.get('user_preview')}\n")
    if files := turn.get("files"):
        listing = ", ".join(f"{item.get('path')} ({item.get('change')})" for item in files)
        _stream(f"    files: {listing}\n")
    _stream(f"    reply: {turn.get('reply_preview')}\n")


def _cmd_agent_sessions_delete(parsed: ParsedInvocation) -> int:
    result = services.agent_sessions_delete(str(parsed.arguments["SESSION_ID"]))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Deleted agent session '{result['session_id']}'.")
    return 0


def _stream(text: str) -> None:
    # Never interpret terminal escapes originating in a model response.
    print("".join(c for c in text if c.isprintable() or c in "\n\t"), end="", flush=True)


def _cmd_live(parsed: ParsedInvocation) -> int:
    op = parsed.path[-1]
    json_mode = parsed.options.get("--json")
    if op == "create":
        result = services.agent_sessions_create(
            _run_prompt(parsed) or "", cwd=parsed.options.get("--cwd"),
            model=parsed.options.get("--model"), config=parsed.options.get("--config"),
        )
    else:
        sid = str(parsed.arguments["SESSION_ID"])
        if op == "send":
            result = services.agent_sessions_send(
                sid, _run_prompt(parsed) or "", steer=bool(parsed.options.get("--steer")),
            )
        elif op == "watch":
            try:
                emit = None if json_mode else _stream
                result = asyncio.run(services.agent_sessions_watch(sid, emit))
            except KeyboardInterrupt:
                return 130
        else:
            result = services.agent_sessions_stop(sid)
    if json_mode:
        emit_json(success_envelope(result))
    elif op == "watch":
        print(f"\n{result['outcome']} · {sid}")
    elif op == "create":
        print(f"Started {result['session_id']} · {result['model_id']}")
        print(f"  snow agent chat --session {result['session_id']}")
    else:
        print(f"{op} accepted · {result['session_id']}")
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("agent", "sessions", "create"): _cmd_live,
    ("agent", "sessions", "send"): _cmd_live,
    ("agent", "sessions", "watch"): _cmd_live,
    ("agent", "sessions", "stop"): _cmd_live,
    ('agent', 'sessions', 'list'): _cmd_agent_sessions_list,
    ('agent', 'sessions', 'show'): _cmd_agent_sessions_show,
    ('agent', 'sessions', 'delete'): _cmd_agent_sessions_delete,
}
