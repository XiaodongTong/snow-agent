"""Declarations of the ``agent worktree`` commands: list, remove and prune
Snow-managed isolated git worktrees for the built-in agent."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

AGENT_WORKTREE_LIST = _leaf(
    path=("agent", "worktree", "list"),
    summary="List Snow-managed git worktrees for the current repository.",
    usage="snow-agent agent worktree list [--cwd PATH] [--json]",
    details=(
        "Inspects the Snow-managed git worktrees belonging to the git"
        " repository containing --cwd (or the current working directory)."
        " Reports each worktree's name, path, branch, base commit, dirty"
        " state, commits ahead of base and whether any running agent session"
        " currently holds its lock."
    ),
    options=(
        _value(
            "--cwd",
            "PATH",
            "Directory inside the target git repository (default: current directory).",
        ),
    ),
    examples=(
        "snow-agent agent worktree list",
        "snow-agent agent worktree list --cwd /workspace/repo --json",
    ),
    output=(
        "stdout: one summary block per managed worktree (name, branch, base"
        " commit, clean/dirty state, ahead count, active session ids, path);"
        " --json: {schema_version, ok, repo_root, count, worktrees:[{name,"
        " path, branch, current_branch, base_ref, base_commit,"
        " origin_repo_root, origin_cwd, owner_kind, owner_id, created_at,"
        " exists, dirty, ahead_commits, active, active_session_ids,"
        " changed_files}]}."
    ),
    errors=(
        ("worktree_not_git", "The --cwd path is not inside a git repository."),
        ("worktree_invalid_path", "A worktree directory or metadata path is a symbolic link."),
        ("git_missing", "The git executable was not found on PATH."),
    ),
    side_effects="Read-only; inspects git state and session locks without modifying files.",
    next_steps=(
        "snow-agent agent chat --worktree NAME",
        "snow-agent agent worktree remove NAME",
    ),
)


AGENT_WORKTREE_REMOVE = _leaf(
    path=("agent", "worktree", "remove"),
    summary="Safely remove a Snow-managed git worktree.",
    usage=(
        "snow-agent agent worktree remove NAME [--cwd PATH] [--force]"
        " [--delete-branch] [--json]"
    ),
    details=(
        "Removes a Snow-managed git worktree and its metadata record. Refuses"
        " to remove a worktree held by a running session (worktree_in_use),"
        " even when --force is passed. Without --force, also refuses when the"
        " worktree has uncommitted changes or commits ahead of its base commit"
        " (worktree_has_changes). By default the worktree's branch is kept;"
        " pass --delete-branch to delete the branch as well."
    ),
    arguments=(
        ArgDecl(
            name="NAME",
            help="Managed worktree name (from 'snow-agent agent worktree list').",
        ),
    ),
    options=(
        _value(
            "--cwd",
            "PATH",
            "Directory inside the target git repository (default: current directory).",
        ),
        _flag(
            "--force",
            "Discard uncommitted changes or unmerged commits when removing the worktree.",
        ),
        _flag(
            "--delete-branch",
            "Also delete the worktree's git branch after removing the checkout.",
        ),
    ),
    examples=(
        "snow-agent agent worktree remove feat-auth",
        "snow-agent agent worktree remove feat-auth --force --delete-branch --json",
    ),
    output=(
        "stdout: confirmation naming the removed worktree, path and branch"
        " disposition; --json: {schema_version, ok, removed, name, path,"
        " branch, branch_deleted}."
    ),
    errors=(
        ("invalid_arguments", "NAME is not a valid worktree slug."),
        ("worktree_not_git", "The --cwd path is not inside a git repository."),
        ("worktree_not_found", "No managed worktree with NAME exists for this repository."),
        ("worktree_in_use", "An active agent session currently holds this worktree."),
        (
            "worktree_has_changes",
            "The worktree has uncommitted changes or commits ahead of base; pass --force.",
        ),
        ("worktree_invalid_path", "A worktree directory or metadata path is a symbolic link."),
        ("git_failed", "git failed to remove the worktree or delete the branch."),
    ),
    side_effects=(
        "Runs 'git worktree remove', deletes the worktree metadata file under"
        " the configuration directory, and optionally deletes the branch."
    ),
    next_steps=("snow-agent agent worktree list",),
)


AGENT_WORKTREE_PRUNE = _leaf(
    path=("agent", "worktree", "prune"),
    summary="Prune stale git worktree records and orphaned Snow metadata.",
    usage="snow-agent agent worktree prune [--cwd PATH] [--json]",
    details=(
        "Runs 'git worktree prune' on the repository and removes orphaned Snow"
        " worktree metadata files whose directories no longer exist or are no"
        " longer registered with git (skipping entries held by active sessions)."
    ),
    options=(
        _value(
            "--cwd",
            "PATH",
            "Directory inside the target git repository (default: current directory).",
        ),
    ),
    examples=(
        "snow-agent agent worktree prune",
        "snow-agent agent worktree prune --cwd /workspace/repo --json",
    ),
    output=(
        "stdout: count and names of pruned stale metadata records; --json:"
        " {schema_version, ok, pruned:[NAME...], count}."
    ),
    errors=(
        ("worktree_not_git", "The --cwd path is not inside a git repository."),
        ("worktree_invalid_path", "A worktree directory or metadata path is a symbolic link."),
        ("git_failed", "git worktree prune failed."),
    ),
    side_effects=(
        "Runs 'git worktree prune' and deletes orphaned metadata files under"
        " the configuration directory."
    ),
    next_steps=("snow-agent agent worktree list",),
)


AGENT_WORKTREE = CommandDecl(
    path=("agent", "worktree"),
    summary="Manage Snow-managed isolated git worktrees for the built-in agent.",
    usage="snow-agent agent worktree SUBCOMMAND [OPTIONS]",
    details=(
        "Snow can isolate a built-in agent session in a dedicated git worktree"
        " under the configuration directory when explicitly requested with"
        " --worktree NAME (or '/worktree' inside 'agent chat'). Use these"
        " commands to inspect managed worktrees for a repository, safely"
        " remove finished worktrees, or prune stale metadata."
    ),
    examples=(
        "snow-agent agent worktree list",
        "snow-agent agent worktree remove feat-auth",
        "snow-agent agent worktree prune",
    ),
    next_steps=("snow-agent agent worktree list",),
    subcommands=(
        AGENT_WORKTREE_LIST,
        AGENT_WORKTREE_REMOVE,
        AGENT_WORKTREE_PRUNE,
    ),
)
