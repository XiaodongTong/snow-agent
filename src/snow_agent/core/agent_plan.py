"""Plan mode: the read-only session mode of ``agent chat`` and the tools that
wait for the user.

Plan mode is a per-session mode of the built-in agent's interactive chat. An
``Auto`` session is the regular one: every tool, subagents that may change the
workspace, and the Goal loop. A ``Plan`` session is read-only: it keeps the
exploration tools (Glob / Grep / Read), the web tools and read-only subagents,
and adds two tools no other session has:

- ``AskUserQuestion`` parks the turn on a card of one to four questions; the
  user picks options or types an answer and the same turn continues.
- ``SubmitPlan`` presents the finished plan; the user approves it for
  implementation, approves it for saving to a file, or keeps planning with
  feedback.

Both tools run on the loop's worker thread and block on
:class:`InteractionChannel` until the host (the chat TUI) hands back what the
user chose, or the turn is interrupted. The channel only exists where a user
can answer: without a host nothing is exposed, so ``agent run``, Goal
verification and every subagent never see the tools.

The mode lives on the toolset (:class:`~snow_agent.core.agent_capability_tools.AgentTools`),
which enforces it twice: tools outside the mode are absent from the schema
list the model receives and are refused by ``execute`` if called anyway.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .agent_tool_cancel import tool_cancelled

AUTO = "auto"
PLAN = "plan"
MODES = (AUTO, PLAN)

#: The tools a Plan session keeps: read-only exploration of the workspace and
#: the web. Everything else (Write, Edit, Bash) is out.
READ_ONLY_TOOLS = frozenset({"Glob", "Grep", "Read", "WebFetch", "WebSearch"})
#: What a Plan session may run without a host: the read-only tools and the
#: (read-only) subagents. The interactive tools need a host on top of this.
PLAN_TOOL_NAMES = READ_ONLY_TOOLS | {"Subagent", "HistorySearch", "HistoryRead"}
#: The subagent role that explores; in Plan mode it keeps its read-only tools.
EXPLORER_ROLE = "explore"

QUESTION_TOOL = "AskUserQuestion"
PLAN_TOOL = "SubmitPlan"
INTERACTIVE_TOOLS = frozenset({QUESTION_TOOL, PLAN_TOOL})

MAX_QUESTIONS = 4
MIN_OPTIONS = 2
MAX_OPTIONS = 4
MAX_HEADER_CHARS = 12
MAX_QUESTION_CHARS = 1000
MAX_LABEL_CHARS = 200
MAX_DESCRIPTION_CHARS = 500
MAX_PLAN_CHARS = 200_000
MAX_PATH_CHARS = 1024

PLAN_MODE_DIRECTIVE = "\n".join(
    [
        "## Plan mode",
        "This session is in Plan mode: a read-only phase for understanding the request, settling",
        "what only the user can decide and producing a complete plan. You cannot modify files or",
        "run commands in Plan mode, and only the user can leave it.",
        "- Explore first: use Glob, Grep and Read (and WebFetch / WebSearch, or the `explore`",
        "subagent) until you understand the code and the request. Do not ask for information you",
        "can find yourself.",
        "- When a decision belongs to the user (requirements, trade-offs, scope), call",
        "AskUserQuestion with concrete options instead of guessing. The turn waits for the answer",
        "and continues with it.",
        "- When the plan is complete, call SubmitPlan with the full plan and a suggested file",
        "path. The user may approve it for implementation, approve it for saving to that file,",
        "or keep planning with feedback; never assume approval and never start implementing on",
        "your own.",
        "- If the user asks for something that needs writing or running commands, explain that it",
        "needs Auto mode (the user switches with shift+tab) and offer to plan it instead.",
    ]
)

QUESTION_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": QUESTION_TOOL,
    "description": (
        "Ask the user up to 4 questions in one call when a decision is theirs"
        " (requirements, trade-offs, scope) rather than something you can find out"
        " yourself. Each question has a short header, the question and 2-4 options"
        " with a one-line description; multiSelect allows several options. The user"
        " can always answer with their own text instead. The turn pauses until the"
        " user answers or dismisses the card, then continues with the answers in"
        " the result."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_QUESTIONS,
                "description": "The questions to ask, in the order the user sees them.",
                "items": {
                    "type": "object",
                    "properties": {
                        "header": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_HEADER_CHARS,
                            "description": "Very short label of the topic (a few words).",
                        },
                        "question": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_QUESTION_CHARS,
                            "description": "The full question, in one or two sentences.",
                        },
                        "options": {
                            "type": "array",
                            "minItems": MIN_OPTIONS,
                            "maxItems": MAX_OPTIONS,
                            "description": "The choices, best first.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {
                                        "type": "string",
                                        "minLength": 1,
                                        "maxLength": MAX_LABEL_CHARS,
                                        "description": "The option's short name.",
                                    },
                                    "description": {
                                        "type": "string",
                                        "minLength": 1,
                                        "maxLength": MAX_DESCRIPTION_CHARS,
                                        "description": "One line on what this choice means.",
                                    },
                                },
                                "required": ["label", "description"],
                                "additionalProperties": False,
                            },
                        },
                        "multiSelect": {
                            "type": "boolean",
                            "default": False,
                            "description": "True when the user may pick several options.",
                        },
                    },
                    "required": ["header", "question", "options"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["questions"],
        "additionalProperties": False,
    },
}

PLAN_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": PLAN_TOOL,
    "description": (
        "Present the finished plan for the user's decision once the research is"
        " complete. `plan` is the full plan in Markdown and is what the user"
        " reviews; `suggested_path` is a workspace-relative file path for saving"
        " it, chosen from this repository's existing layout and naming"
        " conventions. The user may approve it and switch to Auto mode to"
        " implement it now, approve it and switch to Auto mode only to save it to"
        " that path, or stay in Plan mode and send feedback; the result says"
        " which, so read it before doing anything else."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "plan": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_PLAN_CHARS,
                "description": "The complete plan in Markdown.",
            },
            "suggested_path": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_PATH_CHARS,
                "description": (
                    "Where to save the plan if the user chooses to: workspace-relative,"
                    " following this repository's conventions."
                ),
            },
        },
        "required": ["plan", "suggested_path"],
        "additionalProperties": False,
    },
}

INTERACTIVE_SCHEMAS: dict[str, dict[str, Any]] = {
    QUESTION_TOOL: QUESTION_SCHEMA,
    PLAN_TOOL: PLAN_SCHEMA,
}


class InvalidParams(Exception):
    """The arguments of an interactive tool do not match its contract."""


class InteractionUnavailable(Exception):
    """No host can answer: the tool must return without waiting."""


def mode_of(tools: Any) -> str:
    """The session mode of a tool set: ``plan`` when it says so, else ``auto``."""
    return PLAN if getattr(tools, "mode", None) == PLAN else AUTO


# ---- argument validation ------------------------------------------------------


def _text(value: object, key: str, where: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidParams(f"{where}: {key!r} must be a non-empty string.")
    if len(value) > limit:
        raise InvalidParams(f"{where}: {key!r} must be at most {limit} characters.")
    return value.strip()


def _only_keys(item: dict[str, Any], keys: frozenset[str], where: str) -> None:
    unknown = sorted(set(item) - keys)
    if unknown:
        raise InvalidParams(f"{where}: unknown parameter(s) {', '.join(map(repr, unknown))}.")


def parse_questions(params: object) -> tuple[dict[str, Any], ...]:
    """Validate ``AskUserQuestion`` arguments into the questions the card shows."""
    if not isinstance(params, dict):
        raise InvalidParams("Tool parameters must be a JSON object.")
    _only_keys(params, frozenset({"questions"}), QUESTION_TOOL)
    raw = params.get("questions")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_QUESTIONS:
        raise InvalidParams(
            f"'questions' must be a list of 1 to {MAX_QUESTIONS} questions."
        )
    questions: list[dict[str, Any]] = []
    for number, item in enumerate(raw, 1):
        where = f"question {number}"
        if not isinstance(item, dict):
            raise InvalidParams(f"{where} must be a JSON object.")
        _only_keys(item, frozenset({"header", "question", "options", "multiSelect"}), where)
        for key in ("header", "question", "options"):
            if key not in item:
                raise InvalidParams(f"{where}: missing required parameter {key!r}.")
        header = _text(item["header"], "header", where, MAX_HEADER_CHARS)
        question = _text(item["question"], "question", where, MAX_QUESTION_CHARS)
        raw_options = item["options"]
        if not isinstance(raw_options, list) or not MIN_OPTIONS <= len(raw_options) <= MAX_OPTIONS:
            raise InvalidParams(
                f"{where}: 'options' must be a list of {MIN_OPTIONS} to"
                f" {MAX_OPTIONS} options."
            )
        options: list[dict[str, str]] = []
        for option_number, option in enumerate(raw_options, 1):
            option_where = f"{where} option {option_number}"
            if not isinstance(option, dict):
                raise InvalidParams(f"{option_where} must be a JSON object.")
            _only_keys(option, frozenset({"label", "description"}), option_where)
            for key in ("label", "description"):
                if key not in option:
                    raise InvalidParams(f"{option_where}: missing required parameter {key!r}.")
            options.append(
                {
                    "label": _text(option["label"], "label", option_where, MAX_LABEL_CHARS),
                    "description": _text(
                        option["description"], "description", option_where, MAX_DESCRIPTION_CHARS
                    ),
                }
            )
        multi = item.get("multiSelect", False)
        if not isinstance(multi, bool):
            raise InvalidParams(f"{where}: 'multiSelect' must be a boolean.")
        questions.append(
            {"header": header, "question": question, "options": options, "multiSelect": multi}
        )
    return tuple(questions)


def parse_plan(params: object) -> tuple[str, str]:
    """Validate ``SubmitPlan`` arguments into ``(plan, suggested_path)``."""
    if not isinstance(params, dict):
        raise InvalidParams("Tool parameters must be a JSON object.")
    _only_keys(params, frozenset({"plan", "suggested_path"}), PLAN_TOOL)
    for key in ("plan", "suggested_path"):
        if key not in params:
            raise InvalidParams(f"Missing required parameter {key!r}.")
    return (
        _text(params["plan"], "plan", PLAN_TOOL, MAX_PLAN_CHARS),
        _text(params["suggested_path"], "suggested_path", PLAN_TOOL, MAX_PATH_CHARS),
    )


def answer_result(tool: str, answer: dict[str, Any] | None) -> dict[str, Any]:
    """The result envelope of a finished interactive call, as the model gets it.

    ``answer`` is what the host delivered: the chosen ``answers`` for a
    question (empty when the user dismissed the card), the ``decision`` for a
    plan. ``None`` means the turn was interrupted while parked; the loop
    discards that result, so it only maps to the dismissed shape.
    """
    if tool == QUESTION_TOOL:
        answers = list((answer or {}).get("answers") or [])
        return {"ok": True, "data": {"answers": answers, "cancelled": not answers}}
    decision = (answer or {}).get("decision", "revise")
    path = (answer or {}).get("path")
    feedback = (answer or {}).get("feedback")
    notes = {
        "execute": (
            "The user approved the plan. The session is now in Auto mode with the"
            " full tool set: implement the plan now."
        ),
        "save": (
            "The user approved the plan and switched to Auto mode only to save it."
            f" Write the plan to {path} with the Write tool (create its directory"
            " first if needed), then end your turn without changing anything else."
        ),
        "revise": (
            "The user kept Plan mode"
            + (f" and asks for changes: {feedback}" if feedback else " without comments")
            + ". Revise the plan and call SubmitPlan again, or wait for the user's input."
        ),
    }
    data: dict[str, Any] = {"decision": decision, "note": notes.get(decision, notes["revise"])}
    if decision == "save":
        data["path"] = path
    if feedback:
        data["feedback"] = feedback
    return {"ok": True, "data": data}


# ---- the bridge to the host ------------------------------------------------------


@dataclass(frozen=True)
class InteractionRequest:
    """One parked tool call: what the host shows and which call it answers."""

    id: int
    tool: str
    questions: tuple[dict[str, Any], ...] = ()
    plan: str = ""
    suggested_path: str = ""


@dataclass
class _Pending:
    request: InteractionRequest
    event: threading.Event
    answer: dict[str, Any] | None = None


class InteractionChannel:
    """Park one tool call until the host hands back what the user chose.

    The loop runs tools on a worker thread: :meth:`wait` registers the request,
    calls the bound notifier (on that thread) and blocks until :meth:`respond`
    delivers the user's answer or :meth:`cancel` drops the request because the
    turn was interrupted. One request parks at a time, and only a channel with
    a bound host is ``attached``: :meth:`wait` without one raises
    :class:`InteractionUnavailable` instead of blocking forever.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._notify: Callable[[InteractionRequest], None] | None = None
        self._pending: _Pending | None = None
        self._seq = 0

    @property
    def attached(self) -> bool:
        """Whether a host is bound and can therefore answer."""
        with self._lock:
            return self._notify is not None

    @property
    def pending(self) -> InteractionRequest | None:
        """The request parked right now, if any."""
        with self._lock:
            return self._pending.request if self._pending is not None else None

    def bind(self, notify: Callable[[InteractionRequest], None]) -> None:
        """Attach the host that shows a request to the user."""
        with self._lock:
            self._notify = notify

    def unbind(self, notify: Callable[[InteractionRequest], None]) -> None:
        """Detach ``notify`` when it is still the bound host."""
        with self._lock:
            # ``==`` rather than ``is``: a bound method is a new object per access.
            if self._notify == notify:
                self._notify = None

    def wait(self, tool: str, **payload: Any) -> dict[str, Any] | None:
        """Park until the host answers; ``None`` when the request was cancelled."""
        with self._lock:
            if tool_cancelled():
                return None
            notify = self._notify
            if notify is None or self._pending is not None:
                raise InteractionUnavailable("No interactive host can answer this call.")
            self._seq += 1
            pending = _Pending(InteractionRequest(self._seq, tool, **payload), threading.Event())
            self._pending = pending
        try:
            notify(pending.request)
        except Exception:  # noqa: BLE001 - a dead host must not park the tool
            with self._lock:
                self._pending = None
            raise InteractionUnavailable("The interactive host is gone.") from None
        pending.event.wait()
        with self._lock:
            self._pending = None
        return pending.answer

    def respond(self, request_id: int, answer: dict[str, Any]) -> bool:
        """Deliver the user's answer to request ``request_id``; ``False`` if it is gone."""
        with self._lock:
            pending = self._pending
            if pending is None or pending.request.id != request_id:
                return False
            pending.answer = answer
            pending.event.set()
            return True

    def cancel(self) -> bool:
        """Drop the parked request (the turn was interrupted); the tool returns at once."""
        with self._lock:
            pending = self._pending
            self._pending = None
            if pending is None:
                return False
            pending.event.set()
            return True


__all__ = [
    "AUTO",
    "EXPLORER_ROLE",
    "INTERACTIVE_SCHEMAS",
    "INTERACTIVE_TOOLS",
    "InteractionChannel",
    "InteractionRequest",
    "InteractionUnavailable",
    "InvalidParams",
    "MODES",
    "PLAN",
    "PLAN_MODE_DIRECTIVE",
    "PLAN_TOOL",
    "PLAN_TOOL_NAMES",
    "QUESTION_TOOL",
    "READ_ONLY_TOOLS",
    "answer_result",
    "mode_of",
    "parse_plan",
    "parse_questions",
]
