"""High-level capability operations shared by every frontend.

The CLI and any future TUI/agent loop call these functions; the behaviour
lives in the per-domain modules of this package while frontends only parse
input and render results. This module is the stable surface frontends import:
call ``services.<operation>()`` here, and add an operation to the module that
owns its domain (pairing, commands, delegation, daemon, providers, search,
sessions, agent_run) instead of widening this file.
"""

from ..execution import execute
from ..probes import check_command
from ..skills import install_snow_skill
from ..task_queries import local_task_detail
from .agent_run import agent_run_goal, agent_run_task
from .agent_worktrees import (
    agent_worktree_list,
    agent_worktree_prune,
    agent_worktree_remove,
)
from .browser import (
    browser_clean,
    browser_connect,
    browser_run,
    browser_setup,
    browser_status,
)
from .buddies import agent_buddies
from .commands import (
    add_command,
    list_commands,
    remove_command,
    resolve_command,
    run_command,
    show_command,
)
from .config import config_paths, config_show, init_config, run_doctor
from .daemon import daemon_start, daemon_status, daemon_stop, upgrade_package
from .delegation import (
    append_delegation,
    cancel_delegation,
    delegate_config,
    delegate_models,
    delegate_targets,
    delete_delegation,
    list_delegations,
    pause_delegation,
    read_plan_input,
    report_stage,
    resume_delegation,
    show_delegation,
    submit_delegation,
)
from .pairing import (
    await_pairing,
    list_hosts,
    list_paired_devices,
    remove_host,
    show_host,
    start_pairing,
    unpair_device,
)
from .providers import agent_list_models, agent_list_providers, agent_setup_provider
from .rules import agent_rules_add, agent_rules_list, agent_rules_remove, agent_rules_update
from .search import (
    agent_search_add,
    agent_search_list,
    agent_search_remove,
    agent_search_set_default,
)
from .sessions import (
    agent_sessions_create,
    agent_sessions_delete,
    agent_sessions_list,
    agent_sessions_send,
    agent_sessions_show,
    agent_sessions_stop,
    agent_sessions_watch,
)

__all__ = [
    "add_command",
    "agent_list_models",
    "agent_list_providers",
    "agent_buddies",
    "agent_rules_add",
    "agent_rules_list",
    "agent_rules_remove",
    "agent_rules_update",
    "agent_run_goal",
    "agent_run_task",
    "agent_search_add",
    "agent_search_list",
    "agent_search_remove",
    "agent_search_set_default",
    "agent_sessions_create",
    "agent_sessions_delete",
    "agent_sessions_list",
    "agent_sessions_send",
    "agent_sessions_show",
    "agent_sessions_stop",
    "agent_sessions_watch",
    "agent_setup_provider",
    "agent_worktree_list",
    "agent_worktree_prune",
    "agent_worktree_remove",
    "await_pairing",
    "browser_clean",
    "browser_connect",
    "browser_run",
    "browser_setup",
    "browser_status",
    "cancel_delegation",
    "check_command",
    "config_paths",
    "config_show",
    "daemon_start",
    "daemon_status",
    "daemon_stop",
    "delegate_config",
    "delegate_models",
    "delegate_targets",
    "delete_delegation",
    "execute",
    "init_config",
    "install_snow_skill",
    "list_commands",
    "list_delegations",
    "list_hosts",
    "list_paired_devices",
    "local_task_detail",
    "append_delegation",
    "pause_delegation",
    "read_plan_input",
    "remove_command",
    "remove_host",
    "report_stage",
    "resolve_command",
    "resume_delegation",
    "run_command",
    "run_doctor",
    "show_command",
    "show_delegation",
    "show_host",
    "start_pairing",
    "submit_delegation",
    "unpair_device",
    "upgrade_package",
]
