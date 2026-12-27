"""Resources command declarations."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _leaf, _value

COMMAND_ADD = _leaf(
    path=("command", "add"),
    summary="Register a reusable executable on this machine.",
    usage="snow-agent command add NAME --bin EXECUTABLE [--cwd PATH]",
    details=(
        "Only saves and validates the configuration. BIN may be a name found"
        " on PATH or an absolute path. Optional --cwd is an absolute path."
        " Business login state is not verified here."
    ),
    arguments=(ArgDecl(name="NAME", help="Local alias for the command."),),
    options=(
        _value(
            "--bin",
            "EXECUTABLE",
            "Executable name or absolute path on this machine.",
            required=True,
        ),
        _value("--cwd", "PATH", "Working directory on this machine (absolute path)."),
    ),
    examples=(
        "snow-agent command add git --bin git",
        "snow-agent command add meishi --bin /opt/homebrew/bin/meishi",
    ),
    output=("stdout: confirmation; --json: {schema_version, ok, command:{name, bin, cwd}}."),
    errors=(
        ("command_already_exists", "A command with this name exists; nothing was overwritten."),
        ("invalid_command_name", "The name is empty or uses invalid characters."),
        (
            "invalid_bin",
            "The executable value is empty, starts with '-' or contains control characters.",
        ),
        ("invalid_cwd", "The working directory is not an absolute path."),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    next_steps=("snow-agent command check NAME", "snow-agent command show NAME"),
    side_effects="Writes the command entry to the user-level configuration file.",
)

COMMAND_LIST = _leaf(
    path=("command", "list"),
    summary="List registered commands.",
    usage="snow-agent command list",
    examples=("snow-agent command list", "snow-agent command list --json"),
    output=(
        "stdout: one line per command;"
        " --json: {schema_version, ok, commands:[{name, bin, cwd}]}."
    ),
    side_effects="None.",
    next_steps=("snow-agent command show NAME",),
)

COMMAND_SHOW = _leaf(
    path=("command", "show"),
    summary="Show one registered command.",
    usage="snow-agent command show NAME",
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    examples=("snow-agent command show meishi",),
    output="stdout: command fields; --json: {schema_version, ok, command:{name, bin, cwd}}.",
    errors=(("command_not_found", "No command with this name is registered."),),
    side_effects="None.",
    next_steps=("snow-agent command check NAME", "snow-agent command run NAME -- ARGS"),
)

COMMAND_CHECK = _leaf(
    path=("command", "check"),
    summary="Verify that a registered executable can be resolved on this machine.",
    usage="snow-agent command check NAME",
    details=(
        "Checks path resolution and executability in the configured working"
        " directory on this machine. It does not start the program and never"
        " sends --version, --help or other parameters; launch verification"
        " is done with 'command run' using parameters the CLI itself"
        " supports. Success says nothing about business login state."
    ),
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    examples=("snow-agent command check meishi", "snow-agent command check meishi --json"),
    output=(
        "stdout: check verdict and resolved path; --json: {schema_version, ok, command, bin, "
        "cwd, result, resolved_path, error, next_steps}."
    ),
    errors=(
        ("command_not_found", "No command with this name is registered."),
        (
            "cwd_not_found",
            "The configured --cwd does not exist on this machine.",
        ),
        (
            "executable_not_found",
            "The executable could not be resolved on this machine.",
        ),
    ),
    side_effects="Runs only snow-agent's own resolution probe on this machine.",
    next_steps=(
        "snow-agent command run NAME -- --help",
        "snow-agent command add NAME --bin /absolute/path",
    ),
)

COMMAND_RUN = _leaf(
    path=("command", "run"),
    summary="Run a registered executable on this machine.",
    usage="snow-agent command run NAME [--timeout DURATION] -- ARGS...",
    details=(
        "Runs the registered BIN locally, passing everything after '--' "
        "verbatim as arguments. No shell interpretation; use 'sh -c' explicitly when a "
        "shell is needed. The registered --cwd applies when configured."
    ),
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    options=(_value("--timeout", "DURATION", "Total timeout, e.g. 30s, 5m or bare seconds."),),
    examples=(
        "snow-agent command run meishi -- unread",
        "snow-agent command run meishi --json -- --help",
    ),
    output=(
        "stdout: target stdout (text mode) or one result object (--json);"
        " stderr: target stderr and diagnostics. --json fields: schema_version, status,"
        " execution, exit_code, transport_exit_code, stdout, stderr, stdout_encoding,"
        " stderr_encoding, stdout_truncated, stderr_truncated, output_complete,"
        " duration_ms, error."
    ),
    errors=(
        ("command_not_found", "No command with this name is registered."),
        ("invalid_arguments", "The target command is empty or contains NUL bytes."),
        (
            "cwd_not_found",
            "The --cwd does not exist on this machine.",
        ),
        ("timeout", "The command exceeded the total timeout; the outcome is unknown."),
    ),
    side_effects="Executes the target program on this machine with the current user's permissions.",
    next_steps=("snow-agent command check NAME",),
)

COMMAND_REMOVE = _leaf(
    path=("command", "remove"),
    summary="Remove a registered command.",
    usage="snow-agent command remove NAME",
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    examples=("snow-agent command remove meishi",),
    output="stdout: confirmation; --json: {schema_version, ok, removed}.",
    errors=(
        ("command_not_found", "No command with this name is registered."),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    side_effects="Deletes the command entry from the user-level configuration file.",
    next_steps=("snow-agent command list",),
)

EXEC = _leaf(
    path=("exec",),
    summary="Run a one-shot command on this machine.",
    usage="snow-agent exec [--cwd PATH] [--timeout DURATION] -- COMMAND [ARGS...]",
    details=(
        "Everything after '--' is the target argv and is passed verbatim"
        " without shell interpretation; use 'sh -c' explicitly when a shell"
        " is needed. --cwd is a local path. stdin is forwarded when stdin is"
        " a pipe or file; a terminal stdin is replaced with immediate EOF"
        " because no PTY is allocated."
    ),
    options=(
        _value("--cwd", "PATH", "Working directory on this machine (absolute path)."),
        _value("--timeout", "DURATION", "Total timeout, e.g. 30s, 5m or bare seconds."),
    ),
    examples=(
        "snow-agent exec -- git status",
        "snow-agent exec --cwd /workspace/repo --timeout 30s --json -- git status",
    ),
    output=(
        "stdout: target stdout (text mode) or one result object (--json);"
        " stderr: diagnostics (the stderr field may contain both)."
        " --json fields: schema_version, status, execution, exit_code,"
        " transport_exit_code, stdout, stderr, stdout_encoding, stderr_encoding,"
        " stdout_truncated, stderr_truncated, output_complete, duration_ms, error."
    ),
    errors=(
        ("invalid_arguments", "No target command after '--' or NUL bytes in arguments."),
        (
            "cwd_not_found",
            "The --cwd does not exist on this machine.",
        ),
        (
            "timeout",
            "The command exceeded the total timeout; the outcome is unknown.",
        ),
    ),
    side_effects="Executes the target program on this machine with the current user's permissions.",
    next_steps=("snow-agent command add NAME --bin EXECUTABLE",),
)

COMMAND = CommandDecl(
    path=("command",),
    summary="Register reusable local CLI entry points.",
    usage="snow-agent command SUBCOMMAND [OPTIONS]",
    details=(
        "A command is a named executable configuration (name, bin, optional cwd). "
        "It is a reuse config, not a sandbox and not a proxy; it does not shadow any "
        "native program and stores no business credentials."
    ),
    subcommands=(
        COMMAND_ADD,
        COMMAND_LIST,
        COMMAND_SHOW,
        COMMAND_CHECK,
        COMMAND_RUN,
        COMMAND_REMOVE,
    ),
)
