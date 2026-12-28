"""Daemon command declarations."""

from __future__ import annotations

from .types import CommandDecl, _leaf

DAEMON_START = _leaf(
    path=("daemon", "start"),
    summary="Start the local task daemon.",
    usage="snow-agent daemon start",
    details=(
        "Starts the scheduler in the background and returns once it is ready."
        " Already running is reported as such. The daemon recovers interrupted"
        " tasks on start."
    ),
    examples=(
        "snow-agent daemon start",
        "snow-agent daemon start --json",
    ),
    output=(
        "stdout: pid and started state; --json: {schema_version, ok, started,"
        " pid, occupied}. occupied lists this config directory's workspaces"
        " currently held by another config directory's task; tasks for them"
        " queue until that task finishes."
    ),
    errors=(
        ("daemon_start_failed", "The daemon process did not become ready."),
    ),
    side_effects="Runs a background scheduler process on this machine.",
    next_steps=(
        "snow-agent daemon status",
        "snow-agent delegate submit ...",
    ),
)

DAEMON_STOP = _leaf(
    path=("daemon", "stop"),
    summary="Stop scheduling; active workers finish on their own.",
    usage="snow-agent daemon stop",
    details=(
        "Stops the scheduler without touching running tasks: their workers keep"
        " the project locks and complete the current rounds."
    ),
    examples=("snow-agent daemon stop",),
    output="stdout: stop result; --json: {schema_version, ok, stopped, was_running}.",
    errors=(("daemon_stop_failed", "The daemon could not be signalled."),),
    side_effects="Terminates the background scheduler process.",
    next_steps=("snow-agent daemon status",),
)

DAEMON_STATUS = _leaf(
    path=("daemon", "status"),
    summary="Show whether the daemon runs and summarize the queue.",
    usage="snow-agent daemon status",
    examples=("snow-agent daemon status --json",),
    output=(
        "stdout: running state, pid, per-state task counts and active tasks;"
        " --json: {schema_version, ok, running, pid, tasks, active, occupied}."
        " occupied lists this config directory's workspaces currently held by"
        " another config directory's task (holder config directory, daemon"
        " pid, task id)."
    ),
    side_effects="None.",
    next_steps=("snow-agent daemon start", "snow-agent task list"),
)

DAEMON = CommandDecl(
    path=("daemon",),
    summary="Run the delegation scheduler on this machine.",
    usage="snow-agent daemon SUBCOMMAND",
    details=(
        "One daemon instance per user schedules the task queue. It owns no task"
        " truth: stopping it stops scheduling only; running workers keep their"
        " project locks and finish their agent rounds."
    ),
    subcommands=(DAEMON_START, DAEMON_STOP, DAEMON_STATUS),
)
