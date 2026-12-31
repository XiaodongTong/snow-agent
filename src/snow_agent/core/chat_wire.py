"""Local interactive chat protocol. Only these value types and commands cross the socket."""

from __future__ import annotations

from dataclasses import fields, replace
from pathlib import Path
from typing import Any, get_args

from . import agent_goal as goal
from . import agent_runtime as rt
from .agent_background import (
    BackgroundCommandInfo,
    BackgroundNotification,
    SubagentInfo,
    SubagentNotification,
)
from .agent_buddies import BuddyConfig
from .agent_events import TurnEvent
from .agent_images import ImagePart, ImagePrompt, ImageSpan
from .agent_inbox import InboxItem
from .agent_models import ModelEntry, ThinkingChoice
from .agent_plan import InteractionRequest
from .agent_recovery import PendingRequest, Recovery
from .agent_skills import SkillCatalog, SkillEntry, SkippedSkill
from .agent_tools import FileChange
from .agent_usage import ContextUsageSnapshot
from .agent_worktree import EnsuredWorktree, WorktreeContext
from .agent_worktree_metadata import WorktreeMeta
from .errors import SnowError
from .model_messages import TokenUsage

COMMANDS = frozenset(
    """
    submit try_submit_skill list_skills promote resume_inbox recall_text set_mode
    respond_interaction switch_model update_entries start_goal pause_goal resume_goal
    clear_goal enqueue_goal_steering recall_goal_steering retry_request cancel_request
    start_compaction background_commands running_background_commands get_background_command
    stop_background_command stop_all_background_commands enter_worktree exit_worktree
    list_fork_turns fork_session
    stop stop_for_exit clear_outcome
""".split()
)

_RECORDS = {
    cls.__name__: cls
    for cls in (
        *get_args(rt.RuntimeEvent),
        *get_args(TurnEvent),
        *get_args(goal.GoalEvent),
        rt.RuntimeSnapshot,
        rt.RuntimeOutcome,
        rt.SessionInfo,
        rt.ModelSwitchResult,
        rt.SubmitResult,
        rt.ForkTurnItem,
        goal.GoalCriteria,
        goal.GoalBudget,
        goal.CheckOutcome,
        goal.ReviewVerdict,
        goal.GoalRoundRecord,
        goal.GoalSnapshot,
        BackgroundCommandInfo,
        BackgroundNotification,
        SubagentInfo,
        SubagentNotification,
        FileChange,
        ModelEntry,
        ThinkingChoice,
        TokenUsage,
        ContextUsageSnapshot,
        InteractionRequest,
        Recovery,
        PendingRequest,
        InboxItem,
        ImagePart,
        ImageSpan,
        SkillCatalog,
        SkillEntry,
        SkippedSkill,
        BuddyConfig,
        EnsuredWorktree,
        WorktreeContext,
        WorktreeMeta,
        SnowError,
    )
}


def pack(value: Any) -> Any:
    """Tag structured values only. User dictionaries cannot impersonate records."""
    if isinstance(value, ImagePrompt):
        return ["prompt", str(value), pack(value.images)]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return ["path", str(value)]
    if isinstance(value, dict):
        return ["map", {k: pack(v) for k, v in value.items()}]
    if isinstance(value, (list, tuple)):
        return ["tuple" if isinstance(value, tuple) else "list", [pack(v) for v in value]]
    name = type(value).__name__
    if _RECORDS.get(name) is not type(value):
        raise ValueError(f"Unsupported chat record: {name}")
    # Model credentials, recovery context, persisted history and callbacks stay local.
    skip = {
        ModelEntry: ("api_key", "headers"),
        PendingRequest: ("continuation",),
        rt.TurnCommitted: ("save_transcript",),
        rt.SessionInfo: ("turns", "unfinished"),
    }.get(type(value), ())
    if isinstance(value, PendingRequest):
        value = replace(value, messages=(), files=(), user_text="")
    elif isinstance(value, InboxItem):
        value = replace(value, text=str(value.text), task_text=None)
    elif isinstance(value, (rt.TurnStarted, rt.TurnCommitted)):
        value = replace(value, user_text=str(value.user_text))
    return [
        name,
        {
            f.name: pack(getattr(value, f.name))
            for f in fields(value)
            if f.init and f.name not in skip
        },
    ]


def unpack(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    kind, data, *extra = value
    if kind == "path":
        return Path(data)
    if kind == "prompt":
        return ImagePrompt(data, unpack(extra[0]))
    if kind in ("list", "tuple"):
        items = [unpack(v) for v in data]
        return items if kind == "list" else tuple(items)
    kwargs = {k: unpack(v) for k, v in data.items()}
    if kind == "map":
        return kwargs
    if kind not in _RECORDS:
        raise ValueError("Unknown chat record.")
    return _RECORDS[kind](**kwargs)
