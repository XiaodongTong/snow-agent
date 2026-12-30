"""Slash command declarations and keyboard help."""

from __future__ import annotations

TASK_USAGE = "/task <agent> <prompt>"

SIDE_COMMANDS = ("/btw", "/side")
COMPANION_COMMANDS = ("/buddy", "/ask")


def side_command(text: str) -> str | None:
    """Recognize an exact name, including when followed by a pasted line break."""
    if text.startswith("/"):
        name = text.split(maxsplit=1)[0]
        if name in SIDE_COMMANDS:
            return name
    return None


#: Chat slash commands. This table is the single source for ``/help`` and
#: command dispatch; the command menu offers these plus the discovered
#: ``/{skill-name}`` skills (see ``AgentTuiApp.slash_candidates``). A system
#: command keeps its name when a skill is called the same.
CHAT_COMMANDS: tuple[dict[str, str], ...] = (
    {
        "name": "/help",
        "action": "_command_help",
        "usage": "/help",
        "description": "show commands and key help",
    },
    {
        "name": "/model",
        "action": "_command_model",
        "usage": "/model [ID]",
        "completion": "/model ",
        "description": "pick a model and thinking intensity",
    },
    {
        "name": "/model-buddy",
        "action": "_command_model_buddy",
        "usage": "/model-buddy [NAME]",
        "completion": "/model-buddy ",
        "description": "pick the default model and thinking intensity of a Buddy",
    },
    *(
        {
            "name": name,
            "action": "_command_connect",
            "usage": name,
            "description": "configure LLM and Web Search providers or a decision model",
        }
        for name in ("/connect", "/provider")
    ),
    {
        "name": "/decision-model",
        "action": "_command_decision_model",
        "usage": "/decision-model",
        "description": "configure the decision model that admits Buddy follow-ups",
    },
    {
        "name": "/goal",
        "action": "_command_goal",
        "usage": "/goal [ARGS]",
        "completion": "/goal ",
        "description": "goal loop: start / status / pause / resume / clear",
    },
    {
        "name": "/bg",
        "action": "_command_bg",
        "usage": "/bg [list|show|stop]",
        "completion": "/bg ",
        "description": "inspect or stop background commands",
    },
    {
        "name": "/task",
        "action": "_command_task",
        "usage": TASK_USAGE,
        "completion": "/task ",
        "description": "delegate locally · --workflow coding|free · --model · --reasoning",
    },
    {
        "name": "/task-list",
        "action": "_command_task_list",
        "usage": "/task-list [all]",
        "description": "browse queued and active tasks (all: every workspace)",
    },
    {
        "name": "/task-show",
        "action": "_command_task_show",
        "usage": "/task-show [ID]",
        "description": "inspect a task or the latest in this workspace",
    },
    {
        "name": "/task-history",
        "action": "_command_task_history",
        "usage": "/task-history [all]",
        "description": "browse failed and finished tasks (all: every workspace)",
    },
    {
        "name": "/project",
        "action": "_command_project",
        "usage": "/project",
        "description": "switch Git workspaces in a new chat · ctrl+r refresh",
    },
    {
        "name": "/worktree",
        "action": "_command_worktree",
        "usage": "/worktree [status|list|enter|exit]",
        "completion": "/worktree ",
        "description": "inspect, list, enter or exit isolated git worktrees",
    },
    {
        "name": "/sessions",
        "action": "_command_sessions",
        "usage": "/sessions [ID|all]",
        "completion": "/sessions ",
        "description": "browse or resume live and saved sessions (all: every workspace)",
    },
    {
        "name": "/retry",
        "action": "_command_retry",
        "usage": "/retry [cancel]",
        "description": "resume or cancel a pending request or unfinished turn",
    },
    {
        "name": "/resume",
        "action": "_command_resume",
        "usage": "/resume [ID|all]",
        "completion": "/resume ",
        "description": "browse or resume live and saved sessions (all: every workspace)",
    },
    {
        "name": "/fork",
        "action": "_command_fork",
        "usage": "/fork [TURN]",
        "completion": "/fork ",
        "description": "branch this session up to a chosen turn into a new chat",
    },
    {
        "name": "/new",
        "action": "_command_new",
        "usage": "/new",
        "description": "start a fresh unsaved session",
    },
    {
        "name": "/view",
        "action": "_command_view",
        "usage": "/view",
        "description": "toggle final-only output (ctrl+t)",
    },
    {
        "name": "/compact",
        "action": "_command_compact",
        "usage": "/compact",
        "description": "summarize older work while idle and keep the full transcript",
    },
    {
        "name": "/usage",
        "action": "_command_usage",
        "usage": "/usage",
        "description": "show token usage and context window details",
    },
    {
        "name": "/steer",
        "action": "_command_steer",
        "usage": "/steer [TEXT]",
        "completion": "/steer ",
        "description": "steer now, or promote the oldest queued item",
    },
    {
        "name": "/queue",
        "action": "_command_queue",
        "usage": "/queue [TEXT]",
        "completion": "/queue ",
        "description": "queue a follow-up, or list pending items",
    },
    {
        "name": "/clear",
        "action": "_command_clear",
        "usage": "/clear",
        "description": "start a fresh session (keeps saved history)",
    },
    *(
        {
            "name": name,
            "action": f"_command_{name[1:]}",
            "usage": f"{name} <question>",
            "completion": f"{name} ",
            "description": "ask an independent question alongside the main chat",
        }
        for name in SIDE_COMMANDS
    ),
    {
        "name": "/buddy", "action": "_command_buddy", "usage": "/buddy [name]",
        "completion": "/buddy ", "description": "toggle a project companion",
    },
    {
        "name": "/ask", "action": "_command_ask", "usage": "/ask [name] <question>",
        "completion": "/ask ", "description": "ask an active companion agent",
    },
    {
        "name": "/exit",
        "action": "_command_exit",
        "usage": "/exit",
        "description": "quit snow-agent",
    },
    {
        "name": "/quit",
        "action": "_command_exit",
        "usage": "/quit",
        "description": "quit snow-agent",
    },
)


KEY_HELP = [
    ("enter", "Send or queue · empty draft steers the latest queued message"),
    ("ctrl+v", "Paste a clipboard image · ←/→ select it · backspace/delete removes it"),
    ("ctrl+n", "Queue a follow-up · also ctrl+enter"),
    ("ctrl+p", "Promote the oldest queued item to steer"),
    ("shift+enter", "Insert a newline · also ctrl+j, alt+enter or \\ + enter"),
    ("ctrl+c", "Stop turn or goal · when idle, stop latest side question or clear draft"),
    ("esc / ctrl+c", "Go back or cancel in a dialog"),
    ("esc", "Close the slash menu and keep the draft"),
    ("ctrl+d", "Delete right, or quit with an empty draft (offers background when running)"),
    ("ctrl+r", "Search input history"),
    ("ctrl+o", "Toggle tool and thinking details"),
    ("ctrl+t", "Toggle final-only output · also /view"),
    ("shift+tab", "Switch between Auto and Plan mode"),
    ("↑/↓", "Move the cursor · at the edge, recall earlier messages and pending items"),
    ("pageup/pagedown", "Move the draft cursor"),
    ("ctrl+end", "Move to the end of the draft"),
    ("ctrl+w", "Delete the preceding word"),
    ("ctrl+u", "Delete to the start of the line"),
    ("ctrl+k", "Delete to the end of the line"),
    ("ctrl+y", "Yank the last deletion"),
    ("ctrl+_", "Undo"),
    ("?", "Open or close help"),
]
