"""Unified capability declarations.

This module is the single source of truth for the command tree, help text and
the machine-readable capability description. Text help and JSON capability
objects are both rendered from these declarations (see
:mod:`snow_agent.core.help`), so a command's human help and its structured
contract can never drift apart. Frontends may read the declarations directly
instead of spawning the CLI to read help.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PLANNED_COMMANDS = (
    "job",
    "task",
    "daemon",
    "config",
    "doctor",
    "mcp",
    "delegate",
    "agent",
)

_JSON_OPT = (
    "--json",
    None,
    "Emit a machine-readable result object on stdout instead of text.",
)


@dataclass(frozen=True)
class OptDecl:
    """One option of a command."""

    flag: str
    placeholder: str | None
    help: str
    required: bool = False
    default: str | None = None
    kind: str = "value"  # "value" or "flag"
    alias: str | None = None  # accepted alternative spelling, shown in help


@dataclass(frozen=True)
class ArgDecl:
    """One positional argument of a command."""

    name: str
    help: str
    required: bool = True
    variadic: bool = False


@dataclass(frozen=True)
class CommandDecl:
    """One command or command group in the unified declaration."""

    path: tuple[str, ...]
    summary: str
    usage: str
    details: str = ""
    arguments: tuple[ArgDecl, ...] = ()
    options: tuple[OptDecl, ...] = ()
    examples: tuple[str, ...] = ()
    output: str = ""
    errors: tuple[tuple[str, str], ...] = ()
    next_steps: tuple[str, ...] = ()
    side_effects: str = ""
    subcommands: tuple[CommandDecl, ...] = ()
    extra: tuple[str, ...] = field(default=())

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else "snow-agent"

    @property
    def is_group(self) -> bool:
        return bool(self.subcommands)

    def child(self, name: str) -> CommandDecl | None:
        for sub in self.subcommands:
            if sub.name == name:
                return sub
        return None

    def option(self, flag: str) -> OptDecl | None:
        for opt in self.options:
            if opt.flag == flag:
                return opt
        return None


def _value(
    flag: str,
    placeholder: str,
    help_text: str,
    required: bool = False,
    default: str | None = None,
) -> OptDecl:
    return OptDecl(
        flag=flag,
        placeholder=placeholder,
        help=help_text,
        required=required,
        default=default,
        kind="value",
    )


def _flag(flag: str, help_text: str, alias: str | None = None) -> OptDecl:
    return OptDecl(flag=flag, placeholder=None, help=help_text, kind="flag", alias=alias)


def _leaf(**kwargs) -> CommandDecl:
    """Build a leaf command; every leaf accepts the common --json option."""
    options = kwargs.get("options", ())
    kwargs["options"] = tuple(options) + (_flag(_JSON_OPT[0], _JSON_OPT[2]),)
    return CommandDecl(**kwargs)


ROOT = CommandDecl(
    path=(),
    summary="Cross-device command execution and agent orchestration.",
    usage="snow-agent COMMAND [SUBCOMMAND] [OPTIONS] [-- TARGET ARGV...]",
    details=(
        "Snow registers target devices and reusable commands, then runs one-shot or "
        "reusable commands locally or over SSH with the target user's existing login "
        "state. Every command has layered help and a machine-readable result; no "
        "daemon, network or login is needed to read help."
    ),
    options=(
        _flag("--help", "Show help for the current command level.", alias="-h"),
        _flag("--json", "Emit the machine-readable capability object instead of text help."),
        _flag(
            "--no-input",
            "Never prompt; fail with a structured error when input would be required.",
        ),
        _flag(
            "--version",
            "Print the snow-agent version (one line; with --json, a version object).",
        ),
    ),
    examples=(
        "snow-agent host add main --ssh user@192.168.1.10",
        "snow-agent host test main",
        "snow-agent exec --host main -- meishi unread",
    ),
    extra=(
        "QUICK PATH",
        "  snow-agent host add main --ssh user@192.168.1.10   # register the target device",
        "  snow-agent host test main                          # verify connection and execution",
        "  snow-agent exec --host main -- meishi unread       # run once on the target",
        "  For a CLI used repeatedly, register it: command add -> command check -> command run.",
        "",
        "PLANNED (declared in the architecture, not available in this build)",
        f"  {' '.join(PLANNED_COMMANDS)}",
        "  Invoking a planned command returns a structured not_available error.",
    ),
    next_steps=(
        "Run 'snow-agent COMMAND --help' for any command, e.g. 'snow-agent host add --help'.",
        "Run 'snow-agent help COMMAND --format json' for the machine-readable contract.",
    ),
)

HELP = _leaf(
    path=("help",),
    summary="Show help for any command, optionally as a machine-readable object.",
    usage="snow-agent help [PATH...]",
    details=(
        "Prints the layered help of the given command path. '--format json' emits the "
        "capability object generated from the same declaration as the text help."
    ),
    arguments=(
        ArgDecl(
            name="PATH",
            help="Command path, e.g. 'host add'. Omit for the root help.",
            required=False,
            variadic=True,
        ),
    ),
    options=(
        _value("--format", "FORMAT", "Output format: text or json (default: text)."),
        _flag("--json", "Shortcut for '--format json'."),
    ),
    examples=(
        "snow-agent help",
        "snow-agent help host add",
        "snow-agent help command add --format json",
    ),
    output="stdout: help text, or one JSON capability object with --format json;"
    " stderr: diagnostics.",
    errors=(("unknown_command", "The requested command path does not exist."),),
    side_effects="None; help is offline and never starts a daemon or accesses the network.",
)

INIT = _leaf(
    path=("init",),
    summary="Initialize the snow-agent user-level configuration.",
    usage="snow-agent init",
    details=(
        "Creates the user-level configuration file with its schema version. An existing "
        "configuration is never overwritten."
    ),
    examples=("snow-agent init",),
    output=(
        "stdout: created path and state;"
        " --json: {schema_version, ok, config_dir, config_file, created}."
    ),
    errors=(
        (
            "config_version_too_new",
            "The existing configuration was written by a newer schema; it is not touched.",
        ),
    ),
    side_effects=(
        "Creates ~/.snow-agent/config.json (override the directory with"
        " SNOW_AGENT_CONFIG_DIR), owner-only."
    ),
    next_steps=("snow-agent host add main --ssh user@192.168.1.10",),
)

HOST = CommandDecl(
    path=("host",),
    summary="Manage target devices and SSH connections.",
    usage="snow-agent host SUBCOMMAND [OPTIONS]",
    details=(
        "A host is a named SSH destination. Authentication reuses standard SSH config, "
        "keys and agent; snow-agent stores no private keys or business tokens."
    ),
)

HOST_ADD = _leaf(
    path=("host", "add"),
    summary="Register a target device reachable over SSH.",
    usage="snow-agent host add NAME --ssh SSH_DESTINATION",
    details=(
        "Registers only the name and destination; connection is not attempted. The "
        "destination may be an SSH config alias or user@host; port, key and jump host "
        "settings are resolved from your SSH configuration."
    ),
    arguments=(
        ArgDecl(name="NAME", help="Local alias for the device (letters, digits, '.', '_', '-')."),
    ),
    options=(
        _value(
            "--ssh",
            "SSH_DESTINATION",
            "SSH destination, e.g. user@192.168.1.10 or an ~/.ssh/config alias.",
            required=True,
        ),
    ),
    examples=(
        "snow-agent host add main --ssh user@192.168.1.10",
        "snow-agent host add main --ssh main-mac",
    ),
    output=(
        "stdout: confirmation;"
        " --json: {schema_version, ok, host:{name, transport, ssh_destination}}."
    ),
    errors=(
        ("host_already_exists", "A host with this name exists; nothing was overwritten."),
        ("invalid_host_name", "The name is empty or uses invalid characters."),
        (
            "invalid_ssh_destination",
            "The destination is empty, starts with '-' or contains whitespace.",
        ),
        ("reserved_host_name", "'local' is the built-in local target and cannot be registered."),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    next_steps=("snow-agent host test main", "snow-agent exec --host main -- COMMAND [ARGS...]"),
    side_effects="Writes the host entry to the user-level configuration file.",
)

HOST_LIST = _leaf(
    path=("host", "list"),
    summary="List registered target devices.",
    usage="snow-agent host list",
    examples=("snow-agent host list", "snow-agent host list --json"),
    output=(
        "stdout: one line per host;"
        " --json: {schema_version, ok, hosts:[{name, transport, ssh_destination}]}."
    ),
    side_effects="None.",
    next_steps=("snow-agent host show NAME", "snow-agent host test NAME"),
)

HOST_SHOW = _leaf(
    path=("host", "show"),
    summary="Show one registered target device.",
    usage="snow-agent host show NAME",
    arguments=(ArgDecl(name="NAME", help="Registered host alias."),),
    examples=("snow-agent host show main",),
    output=(
        "stdout: host fields;"
        " --json: {schema_version, ok, host:{name, transport, ssh_destination}}."
    ),
    errors=(("host_not_found", "No host with this name is registered."),),
    side_effects="None.",
    next_steps=("snow-agent host test main",),
)

HOST_TEST = _leaf(
    path=("host", "test"),
    summary="Check connection, authentication and the target execution environment.",
    usage="snow-agent host test NAME",
    details=(
        "Runs no business commands. Checks: connection with non-interactive "
        "authentication (BatchMode), availability of /bin/sh, basic execution through "
        "the snow-agent entry, and whether remote startup scripts pollute stdout. "
        "Success says nothing about any business CLI's login state; verify that with "
        "the CLI's own non-interactive commands."
    ),
    arguments=(ArgDecl(name="NAME", help="Registered host alias."),),
    examples=("snow-agent host test main", "snow-agent host test main --json"),
    output=(
        "stdout: one result per check plus an overall status; --json: {schema_version, ok, host, "
        "status, checks:[{name, result, detail}], error, next_steps}."
    ),
    errors=(
        ("host_not_found", "No host with this name is registered."),
        (
            "transport_failed",
            "The SSH session ended without a result record; see the report for recovery steps.",
        ),
    ),
    side_effects="Opens SSH connections to the target and runs only snow-agent's own probes.",
    next_steps=(
        "snow-agent exec --host main -- COMMAND [ARGS...]",
        "snow-agent command add NAME --host main --bin EXECUTABLE",
    ),
)

HOST_REMOVE = _leaf(
    path=("host", "remove"),
    summary="Remove a registered target device.",
    usage="snow-agent host remove NAME",
    arguments=(ArgDecl(name="NAME", help="Registered host alias."),),
    examples=("snow-agent host remove main",),
    output="stdout: confirmation; --json: {schema_version, ok, removed}.",
    errors=(
        ("host_not_found", "No host with this name is registered."),
        (
            "host_in_use",
            "Registered commands still reference this host; the reference list is returned.",
        ),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    side_effects="Deletes the host entry from the user-level configuration file.",
    next_steps=("snow-agent host list",),
)

COMMAND = CommandDecl(
    path=("command",),
    summary="Register reusable local or remote CLI entry points.",
    usage="snow-agent command SUBCOMMAND [OPTIONS]",
    details=(
        "A command is a named executable configuration (name, host, bin, optional cwd). "
        "It is a reuse config, not a sandbox and not a proxy; it does not shadow any "
        "native program and stores no business credentials."
    ),
)

COMMAND_ADD = _leaf(
    path=("command", "add"),
    summary="Register a reusable executable on a host.",
    usage="snow-agent command add NAME --host HOST --bin EXECUTABLE",
    details=(
        "Only saves and validates the configuration. BIN may be a name found via the "
        "target's SSH session PATH or an absolute path. Optional --cwd is an absolute "
        "path on the target host. Business login state is not verified here."
    ),
    arguments=(ArgDecl(name="NAME", help="Local alias for the command."),),
    options=(
        _value(
            "--host", "HOST", "Registered host alias, or the built-in 'local'.", default="local"
        ),
        _value(
            "--bin",
            "EXECUTABLE",
            "Executable name or absolute path on the target host.",
            required=True,
        ),
        _value("--cwd", "PATH", "Working directory on the target host (absolute path)."),
    ),
    examples=(
        "snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi",
        "snow-agent command add git --host local --bin git",
    ),
    output=(
        "stdout: confirmation; --json: {schema_version, ok, command:{name, host, bin, cwd}}."
    ),
    errors=(
        ("command_already_exists", "A command with this name exists; nothing was overwritten."),
        ("host_not_found", "The referenced host is not registered."),
        ("invalid_command_name", "The name is empty or uses invalid characters."),
        (
            "invalid_bin",
            "The executable value is empty, starts with '-' or contains control characters.",
        ),
        ("invalid_cwd", "The working directory is not an absolute path on the target host."),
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
        " --json: {schema_version, ok, commands:[{name, host, bin, cwd}]}."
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
    output="stdout: command fields; --json: {schema_version, ok, command:{name, host, bin, cwd}}.",
    errors=(("command_not_found", "No command with this name is registered."),),
    side_effects="None.",
    next_steps=("snow-agent command check NAME", "snow-agent command run NAME -- ARGS"),
)

COMMAND_CHECK = _leaf(
    path=("command", "check"),
    summary="Verify that a registered executable can be resolved on its host.",
    usage="snow-agent command check NAME",
    details=(
        "Checks path resolution and executability on the target host in the configured "
        "working directory. It does not start the program and never sends --version, "
        "--help or other parameters; launch verification is done with 'command run' "
        "using parameters the CLI itself supports. Success says nothing about business "
        "login state."
    ),
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    examples=("snow-agent command check meishi", "snow-agent command check meishi --json"),
    output=(
        "stdout: check verdict and resolved path; --json: {schema_version, ok, command, host, bin, "
        "cwd, result, resolved_path, error, next_steps}."
    ),
    errors=(
        ("command_not_found", "No command with this name is registered."),
        (
            "cwd_not_found",
            "For local execution, the configured --cwd does not exist on the local machine.",
        ),
        (
            "remote_cwd_unavailable",
            "The configured working directory is not available on the target.",
        ),
        ("remote_executable_not_found", "The executable could not be resolved on the target."),
    ),
    side_effects="Opens an SSH connection and runs only snow-agent's own resolution probe.",
    next_steps=(
        "snow-agent command run NAME -- --help",
        "snow-agent command add NAME --host HOST --bin /absolute/path",
    ),
)

COMMAND_RUN = _leaf(
    path=("command", "run"),
    summary="Run a registered executable on its host.",
    usage="snow-agent command run NAME [--timeout DURATION] -- ARGS...",
    details=(
        "Runs the registered BIN on the registered host, passing everything after '--' "
        "verbatim as arguments. No shell interpretation; use 'sh -c' explicitly when a "
        "shell is needed (it executes with the target account's permissions). The "
        "registered --cwd applies when configured."
    ),
    arguments=(ArgDecl(name="NAME", help="Registered command alias."),),
    options=(_value("--timeout", "DURATION", "Total timeout, e.g. 30s, 5m or bare seconds."),),
    examples=(
        "snow-agent command run meishi -- unread",
        "snow-agent command run meishi --json -- --help",
    ),
    output=(
        "stdout: target stdout (text mode) or one result object (--json);"
        " stderr: target stderr and diagnostics. --json fields: schema_version, host, status,"
        " execution, exit_code, transport_exit_code, stdout, stderr, stdout_encoding,"
        " stderr_encoding, stdout_truncated, stderr_truncated, output_complete,"
        " duration_ms, error."
    ),
    errors=(
        ("command_not_found", "No command with this name is registered."),
        ("invalid_arguments", "The target command is empty or contains NUL bytes."),
        (
            "cwd_not_found",
            "For local execution, the --cwd does not exist on the execution host.",
        ),
        ("timeout", "The command exceeded the total timeout; the outcome is unknown."),
    ),
    side_effects=(
        "Executes the target program on the configured host with the SSH user's permissions."
    ),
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
    summary="Run a one-shot command locally or on a registered host.",
    usage="snow-agent exec [--host HOST] [--cwd PATH] [--timeout DURATION] -- COMMAND [ARGS...]",
    details=(
        "Defaults to local execution; --host selects a registered device. Everything "
        "after '--' is the target argv and is passed verbatim without shell "
        "interpretation; use 'sh -c' explicitly when a shell is needed (it executes "
        "with the target account's permissions). --cwd is always a path on the "
        "execution host, not on the calling machine. stdin is forwarded when stdin is "
        "a pipe or file; a terminal stdin is replaced with immediate EOF because no "
        "PTY is allocated."
    ),
    options=(
        _value(
            "--host", "HOST", "Registered host alias, or the built-in 'local'.", default="local"
        ),
        _value(
            "--cwd",
            "PATH",
            "Working directory on the execution host (absolute path for remote hosts).",
        ),
        _value("--timeout", "DURATION", "Total timeout, e.g. 30s, 5m or bare seconds."),
    ),
    examples=(
        "snow-agent exec -- git status",
        "snow-agent exec --host main -- meishi unread",
        "snow-agent exec --host main --cwd /workspace/repo --timeout 30s --json -- git status",
    ),
    output=(
        "stdout: target stdout (text mode) or one result object (--json);"
        " stderr: target stderr and diagnostics (the stderr field may contain both)."
        " --json fields: schema_version, host, status, execution, exit_code,"
        " transport_exit_code, stdout, stderr, stdout_encoding, stderr_encoding,"
        " stdout_truncated, stderr_truncated, output_complete, duration_ms, error."
    ),
    errors=(
        ("host_not_found", "The requested host is not registered."),
        ("invalid_arguments", "No target command after '--' or NUL bytes in arguments."),
        ("invalid_cwd", "For remote execution --cwd must be an absolute path on the target host."),
        (
            "cwd_not_found",
            "For local execution, the --cwd does not exist on the execution host.",
        ),
        ("remote_cwd_unavailable", "The target reported the working directory as unavailable."),
        ("remote_executable_not_found", "The target could not find or execute the program."),
        (
            "transport_failed",
            "The SSH session ended without a result record; the outcome is unknown.",
        ),
        ("timeout", "The command exceeded the total timeout; the outcome is unknown."),
    ),
    side_effects=(
        "Executes the target program locally or on the target host with that user's permissions."
    ),
    next_steps=(
        "snow-agent host test main",
        "snow-agent command add NAME --host main --bin EXECUTABLE",
    ),
)

HOST = CommandDecl(
    path=("host",),
    summary=HOST.summary,
    usage=HOST.usage,
    details=HOST.details,
    subcommands=(HOST_ADD, HOST_LIST, HOST_SHOW, HOST_TEST, HOST_REMOVE),
)

COMMAND = CommandDecl(
    path=("command",),
    summary=COMMAND.summary,
    usage=COMMAND.usage,
    details=COMMAND.details,
    subcommands=(
        COMMAND_ADD,
        COMMAND_LIST,
        COMMAND_SHOW,
        COMMAND_CHECK,
        COMMAND_RUN,
        COMMAND_REMOVE,
    ),
)

ROOT = CommandDecl(
    path=(),
    summary=ROOT.summary,
    usage=ROOT.usage,
    details=ROOT.details,
    options=ROOT.options,
    examples=ROOT.examples,
    next_steps=ROOT.next_steps,
    extra=ROOT.extra,
    subcommands=(HELP, INIT, HOST, COMMAND, EXEC),
)


def root_decl() -> CommandDecl:
    """The root of the command tree."""
    return ROOT


def find_command(path: tuple[str, ...]) -> CommandDecl | None:
    """Resolve a command path to its declaration, or None when unknown."""
    current = ROOT
    for name in path:
        current = current.child(name)
        if current is None:
            return None
    return current
