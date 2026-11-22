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
    "config",
    "doctor",
    "mcp",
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
    summary="Cross-device agent orchestration over LAN pairings.",
    usage="snow-agent COMMAND [SUBCOMMAND] [OPTIONS] [-- TARGET ARGV...]",
    details=(
        "Snow pairs devices on the local network and delegates development"
        " work to native coding agents. One-shot and reusable commands run on"
        " this device only; a paired device serves delegation and task"
        " operations and nothing else. Every command has layered help and a"
        " machine-readable result; no daemon, network or login is needed to"
        " read help."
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
        "snow-agent daemon start --port 8801",
        "snow-agent host pair http://192.168.1.10:8801 main",
        "snow-agent delegate submit --host main --cwd /workspace/repo --agent codex"
        " --file plan.md",
    ),
    extra=(
        "QUICK PATH",
        "  snow-agent daemon start --port 8801                  # on the device to call;",
        "                                                        # it prints http://<ip>:8801",
        "  snow-agent host pair http://192.168.1.10:8801 main   # on the calling device;",
        "                                                        # confirm in the target's browser",
        "  snow-agent delegate submit --host main --cwd /repo --agent codex --file plan.md",
        "  Pairings are per-direction and serve delegation/task operations only;",
        "  'exec' and 'command' run on this device.",
        "",
        "PLANNED (declared in the architecture, not available in this build)",
        f"  {' '.join(PLANNED_COMMANDS)}",
        "  Invoking a planned command returns a structured not_available error.",
    ),
    next_steps=(
        "Run 'snow-agent COMMAND --help' for any command, e.g. 'snow-agent host pair --help'.",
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
    next_steps=("snow-agent host pair http://<target-ip>:<port> main",),
)

SKILL = _leaf(
    path=("skill",),
    summary="Install the optional snow Skill into supported agent skill directories.",
    usage="snow-agent skill [AGENT...]",
    details=(
        "Writes a thin discovery Skill named 'snow' so calling agents that load Skills "
        "can notice snow-agent and learn to delegate via layered --help. With no AGENT "
        "arguments, installs to every delivered target (codex, opencode, claude-code, "
        "antigravity, zcode, cursor). Codex and cursor share "
        "~/.agents/skills/snow/SKILL.md; each selected agent is still reported, and "
        "shared_with names the other supported agents on that path. The CLI remains "
        "fully usable without this Skill."
    ),
    arguments=(
        ArgDecl(
            name="AGENT",
            help=(
                "Delegation agent id to install into: codex, opencode, claude-code, "
                "antigravity, zcode, or cursor. Omit to install into all six. "
                "Repeated names install once. Codex and cursor share "
                "~/.agents/skills/snow/SKILL.md."
            ),
            required=False,
            variadic=True,
        ),
    ),
    examples=(
        "snow-agent skill",
        "snow-agent skill cursor",
        "snow-agent skill claude-code",
        "snow-agent skill codex opencode",
        "snow-agent skill --json",
    ),
    output=(
        "stdout: one line per selected agent with path and status; a shared path "
        "appends '; shared with <agent>'. "
        "--json: {schema_version, ok, installations:[{agent, path, status, shared_with}]}. "
        "status is created or updated. shared_with lists the other supported agents "
        "that use the same path (empty when the path is not shared), including agents "
        "not selected in this call."
    ),
    errors=(
        ("unknown_agent", "An AGENT value is not a delivered delegation target."),
        (
            "skill_target_unsupported",
            "The agent is a delegation target without a verified Skill install"
            " location.",
        ),
    ),
    side_effects=(
        "Creates or overwrites <agent-skills-root>/snow/SKILL.md under the user home. "
        "Each distinct path is written once per invocation. "
        "claude-code: ~/.claude/skills; codex and cursor: ~/.agents/skills; "
        "opencode: ~/.config/opencode/skills; antigravity: ~/.gemini/config/skills; "
        "zcode: ~/.zcode/skills."
    ),
    next_steps=(
        "snow-agent --help",
        "snow-agent delegate targets",
        "snow-agent delegate submit --help",
    ),
)

UPGRADE = _leaf(
    path=("upgrade",),
    summary="Update this snow-agent install to the latest stable PyPI release.",
    usage="snow-agent upgrade [--check]",
    details=(
        "Compares this process with the newest stable snow-agent release on PyPI "
        "and, when a newer release exists, upgrades the install that is running "
        "this command. pip installs use this interpreter's pip; pipx and uv tool "
        "installs use that tool's upgrade command. An editable checkout, a local "
        "or VCS install, and a one-shot uvx run are left unchanged. --check only "
        "reports the comparison. snow and snow-agent are the same command. "
        "The version check follows curl's proxy environment: https_proxy if set, "
        "otherwise all_proxy, skipping hosts in no_proxy. When none of those "
        "variables are set, it uses the operating-system proxy. TLS verification "
        "stays enabled. upgrade_check_failed details.reason is the underlying "
        "error with URL userinfo removed."
    ),
    options=(
        _flag("--check", "Report the latest PyPI release and do not install anything."),
    ),
    examples=(
        "snow-agent upgrade",
        "snow-agent upgrade --check",
        "snow-agent upgrade --check --json",
    ),
    output=(
        "stdout: a status line and next steps. --json: {schema_version, ok, version,"
        " latest_version, installed_version, update_available, updated, installer,"
        " can_upgrade, blocker, checked_only, restart_required, daemon_running,"
        " next_steps}. installer is pip, pipx, uv, ephemeral, editable, unmanaged,"
        " or missing. blocker is an error code when a newer release cannot be"
        " installed, otherwise null."
    ),
    errors=(
        (
            "upgrade_check_failed",
            "The latest release could not be read from https://pypi.org.",
        ),
        (
            "upgrade_failed",
            "The installer exited non-zero, timed out, or left the version unchanged.",
        ),
        (
            "upgrade_tool_missing",
            "pip, pipx, or uv is required for this install and was not available.",
        ),
        (
            "upgrade_editable",
            "An editable source checkout is not replaced with a PyPI release.",
        ),
        (
            "upgrade_unmanaged",
            "A local-path or VCS install is not replaced with a PyPI release.",
        ),
        (
            "upgrade_ephemeral",
            "A one-shot uvx/uv tool run has no persistent install to replace.",
        ),
        (
            "upgrade_not_installed",
            "This process has no snow-agent distribution metadata to upgrade.",
        ),
        (
            "upgrade_version_unsupported",
            "The running version is not an X.Y.Z release and cannot be compared.",
        ),
    ),
    side_effects=(
        "Contacts https://pypi.org to read the latest stable release. Without"
        " --check, a pip, pipx, or uv tool install is replaced in place. Does not"
        " use sudo, does not restart a running daemon, and does not modify an"
        " editable, local, VCS, or uvx install. The running process keeps the old"
        " code until a new command starts. A running daemon keeps scheduling on"
        " the old code until it is restarted; workers already running finish the"
        " current round on the old code."
    ),
    next_steps=(
        "snow-agent upgrade --check",
        "snow-agent --version",
    ),
)

HOST = CommandDecl(
    path=("host",),
    summary="Manage devices paired over the local network.",
    usage="snow-agent host SUBCOMMAND [OPTIONS]",
    details=(
        "A device becomes callable when its daemon listens on a port"
        " ('daemon start --port') and its owner confirms a pairing in its"
        " browser. 'pair' is the caller's side; 'paired' and 'unpair' are the"
        " callee's side. Each direction pairs independently: pairing with a"
        " device never lets it call you back."
    ),
)

HOST_PAIR = _leaf(
    path=("host", "pair"),
    summary="Pair with a listening device after its owner confirms.",
    usage="snow-agent host pair ADDRESS NAME [--timeout DURATION]",
    details=(
        "ADDRESS is the http://<ip>:<port> the target device printed when its"
        " daemon started. The command creates a one-time pairing code and"
        " prints a confirmation link on stderr — open it in a browser ON the"
        " target device; other devices cannot complete the pairing. The"
        " command then blocks until the owner confirms, the code expires or"
        " the timeout passes. On confirmation the pairing credential is"
        " stored under NAME and the previous record with that name is"
        " replaced. The link contains no long-term credential; browser"
        " history cannot call anything. The caller IP is captured"
        " automatically from the connection and is the only IP the"
        " credential later works from."
    ),
    arguments=(
        ArgDecl(name="ADDRESS", help="Target listener address, e.g. http://192.168.1.10:8801."),
        ArgDecl(name="NAME", help="Local alias for the device (letters, digits, '.', '_', '-')."),
    ),
    options=(
        _value(
            "--timeout",
            "DURATION",
            "How long to wait for confirmation, e.g. 30s, 5m or bare seconds"
            " (default: 10m).",
            default="10m",
        ),
    ),
    examples=(
        "snow-agent host pair http://192.168.1.10:8801 main",
        "snow-agent host pair http://192.168.1.10:8801 main --timeout 2m --json",
    ),
    output=(
        "stderr: the pairing link while waiting; stdout after the wait:"
        " confirmation with the paired IP. --json: {schema_version, ok,"
        " host:{name, transport, address, paired_ip}, status}."
    ),
    errors=(
        ("invalid_host_name", "The name is empty or uses invalid characters."),
        ("invalid_pairing_address", "The address is not a bare http://<host>:<port> origin."),
        ("pairing_unreachable", "No pairing endpoint answered at the address."),
        ("pairing_denied", "The owner denied the pairing on the target device."),
        ("pairing_expired", "The pairing code expired before confirmation."),
        ("pairing_timeout", "The pairing was not confirmed before --timeout."),
        ("pairing_busy", "Too many pairings are already waiting on the target."),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    next_steps=(
        "snow-agent delegate submit --host NAME --cwd PATH --agent AGENT --file PLAN.md",
        "snow-agent task list --host NAME",
    ),
    side_effects=(
        "Contacts the target's daemon over the LAN and, on confirmation,"
        " writes the pairing (address and credential) to the user-level"
        " configuration file."
    ),
)

HOST_LIST = _leaf(
    path=("host", "list"),
    summary="List registered devices.",
    usage="snow-agent host list",
    examples=("snow-agent host list", "snow-agent host list --json"),
    output=(
        "stdout: one line per device; --json: {schema_version, ok,"
        " hosts:[{name, transport, address} or {name, transport,"
        " ssh_destination}]}. Legacy SSH records are listed with a re-pair"
        " hint."
    ),
    side_effects="None.",
    next_steps=("snow-agent host show NAME", "snow-agent host pair ADDRESS NAME"),
)

HOST_SHOW = _leaf(
    path=("host", "show"),
    summary="Show one registered device.",
    usage="snow-agent host show NAME",
    arguments=(ArgDecl(name="NAME", help="Registered device alias."),),
    examples=("snow-agent host show main",),
    output=(
        "stdout: device fields; --json: {schema_version, ok, host:{name,"
        " transport, address} or {name, transport, ssh_destination}}. The"
        " pairing credential is never shown."
    ),
    errors=(
        ("host_not_found", "No device with this name is registered."),
    ),
    side_effects="None.",
    next_steps=("snow-agent host pair ADDRESS NAME",),
)

HOST_REMOVE = _leaf(
    path=("host", "remove"),
    summary="Remove a registered device.",
    usage="snow-agent host remove NAME",
    arguments=(ArgDecl(name="NAME", help="Registered device alias."),),
    examples=("snow-agent host remove main",),
    output="stdout: confirmation; --json: {schema_version, ok, removed}.",
    errors=(
        ("host_not_found", "No device with this name is registered."),
        (
            "host_in_use",
            "Registered commands still reference this device; the reference list is returned.",
        ),
        (
            "config_version_too_new",
            "The configuration was written by a newer schema; it is not modified.",
        ),
    ),
    side_effects="Deletes the device entry from the user-level configuration file.",
    next_steps=("snow-agent host list",),
)

HOST_PAIRED = _leaf(
    path=("host", "paired"),
    summary="List devices whose calls this machine accepts.",
    usage="snow-agent host paired",
    details=(
        "The callee's view: every confirmed pairing names the caller and the"
        " whitelisted IP. Pairings survive daemon restarts; a daemon must be"
        " listening again ('daemon start --port') for any of them to call."
    ),
    examples=("snow-agent host paired", "snow-agent host paired --json"),
    output=(
        "stdout: one line per pairing; --json: {schema_version, ok,"
        " pairings:[{name, ip, paired_at}]}."
    ),
    side_effects="None.",
    next_steps=("snow-agent host unpair NAME", "snow-agent daemon status"),
)

HOST_UNPAIR = _leaf(
    path=("host", "unpair"),
    summary="Revoke one device's pairing; its next call is rejected.",
    usage="snow-agent host unpair NAME",
    details=(
        "Removes the pairing immediately; no restart is needed. The calling"
        " device keeps its stored record and learns of the revocation from"
        " the rejection on its next call."
    ),
    arguments=(ArgDecl(name="NAME", help="Name the caller chose at pairing."),),
    examples=("snow-agent host unpair backup",),
    output="stdout: confirmation; --json: {schema_version, ok, removed}.",
    errors=(
        ("pairing_not_found", "No device paired under this name on this machine."),
        ("pairing_store_corrupt", "The pairing store is unreadable; repair or remove it."),
    ),
    side_effects="Deletes the pairing from this machine's pairing store.",
    next_steps=("snow-agent host paired",),
)

COMMAND = CommandDecl(
    path=("command",),
    summary="Register reusable local CLI entry points.",
    usage="snow-agent command SUBCOMMAND [OPTIONS]",
    details=(
        "A command is a named executable configuration (name, host, bin, optional cwd). "
        "It is a reuse config, not a sandbox and not a proxy; it does not shadow any "
        "native program and stores no business credentials. Commands execute on this"
        " device only; cross-device work goes through delegation."
    ),
)

COMMAND_ADD = _leaf(
    path=("command", "add"),
    summary="Register a reusable executable on this device.",
    usage="snow-agent command add NAME [--host local] --bin EXECUTABLE",
    details=(
        "Only saves and validates the configuration. BIN may be a name found"
        " on PATH or an absolute path. Optional --cwd is an absolute path."
        " Business login state is not verified here."
    ),
    arguments=(ArgDecl(name="NAME", help="Local alias for the command."),),
    options=(
        _value(
            "--host", "HOST", "Execution host; only the built-in 'local' is accepted.",
            default="local",
        ),
        _value(
            "--bin",
            "EXECUTABLE",
            "Executable name or absolute path on this device.",
            required=True,
        ),
        _value("--cwd", "PATH", "Working directory on this device (absolute path)."),
    ),
    examples=(
        "snow-agent command add git --host local --bin git",
        "snow-agent command add meishi --host local --bin /opt/homebrew/bin/meishi",
    ),
    output=(
        "stdout: confirmation; --json: {schema_version, ok, command:{name, host, bin, cwd}}."
    ),
    errors=(
        ("command_already_exists", "A command with this name exists; nothing was overwritten."),
        (
            "remote_exec_unsupported",
            "A host other than 'local' was given; commands run on this device only.",
        ),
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
    summary="Verify that a registered executable can be resolved on this device.",
    usage="snow-agent command check NAME",
    details=(
        "Checks path resolution and executability in the configured working"
        " directory on this device. It does not start the program and never"
        " sends --version, --help or other parameters; launch verification"
        " is done with 'command run' using parameters the CLI itself"
        " supports. Success says nothing about business login state. A"
        " command still pointing at another device reports the structured"
        " re-pair or delegation guidance."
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
            "The configured --cwd does not exist on this machine.",
        ),
        (
            "remote_executable_not_found",
            "The executable could not be resolved on this device.",
        ),
        (
            "remote_exec_unsupported",
            "The command points at a paired device; commands run locally only.",
        ),
        (
            "ssh_transport_removed",
            "The command points at a legacy SSH record and guides re-pairing.",
        ),
    ),
    side_effects="Runs only snow-agent's own resolution probe on this device.",
    next_steps=(
        "snow-agent command run NAME -- --help",
        "snow-agent command add NAME --host local --bin /absolute/path",
    ),
)

COMMAND_RUN = _leaf(
    path=("command", "run"),
    summary="Run a registered executable on this device.",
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
            "The --cwd does not exist on this machine.",
        ),
        (
            "remote_exec_unsupported",
            "The command points at another device; commands run locally only.",
        ),
        (
            "ssh_transport_removed",
            "The command points at a legacy SSH record and guides re-pairing.",
        ),
        ("timeout", "The command exceeded the total timeout; the outcome is unknown."),
    ),
    side_effects="Executes the target program on this device with the current user's permissions.",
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
    summary="Run a one-shot command on this device.",
    usage="snow-agent exec [--cwd PATH] [--timeout DURATION] -- COMMAND [ARGS...]",
    details=(
        "Execution is local-only; cross-device command execution was removed"
        " with the SSH transport. A pairing serves delegation and task"
        " operations, not arbitrary commands. Everything after '--' is the"
        " target argv and is passed verbatim without shell interpretation;"
        " use 'sh -c' explicitly when a shell is needed. --cwd is a local"
        " path. stdin is forwarded when stdin is a pipe or file; a terminal"
        " stdin is replaced with immediate EOF because no PTY is allocated."
    ),
    options=(
        _value("--cwd", "PATH", "Working directory on this device (absolute path)."),
        _value("--timeout", "DURATION", "Total timeout, e.g. 30s, 5m or bare seconds."),
    ),
    examples=(
        "snow-agent exec -- git status",
        "snow-agent exec --cwd /workspace/repo --timeout 30s --json -- git status",
    ),
    output=(
        "stdout: target stdout (text mode) or one result object (--json);"
        " stderr: diagnostics (the stderr field may contain both)."
        " --json fields: schema_version, host, status, execution, exit_code,"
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
    side_effects="Executes the target program on this device with the current user's permissions.",
    next_steps=(
        "snow-agent command add NAME --host local --bin EXECUTABLE",
    ),
)

DELEGATE = CommandDecl(
    path=("delegate",),
    summary="Submit development work to native coding agents.",
    usage="snow-agent delegate SUBCOMMAND [OPTIONS]",
    details=(
        "Delegation runs a task on the device that owns the project. --workflow"
        " selects the pipeline and defaults to coding: any task that may change"
        " code must use coding, where the agent implements, self-tests and"
        " lands a verified git commit. free just runs the prompt in the agent"
        " and creates no git commit; reserve it for deliverables that are not"
        " code changes, such as a test report or research. Delivered targets"
        " are codex, opencode, claude-code, antigravity, zcode and cursor;"
        " both workflows apply to every delivered target. Only targets passing"
        " the current device's checks are listed."
    ),
)

DELEGATE_SUBMIT = _leaf(
    path=("delegate", "submit"),
    summary="Submit one plan as a persistent, queued task.",
    usage=(
        "snow-agent delegate submit --cwd PATH --agent AGENT --title TITLE"
        " (--file FILE | --task TEXT)"
        " [--host HOST] [--workflow coding|free] [--idempotency-key KEY]"
    ),
    details=(
        "The plan file is read on the calling machine, transferred as an immutable"
        " UTF-8 snapshot (max 256 KiB) and executed on the device that owns the"
        " project directory (--host, default local). Submission returns a task id"
        " immediately; the queue and agent rounds continue on the execution"
        " device without the caller staying online. --title is the task's short"
        " human-facing summary shown by task list/show: distill what the task"
        " should do into one line of fewer than 50 characters. --workflow selects"
        " the pipeline and defaults to coding. Any task that may change code must"
        " use coding: unless the user explicitly asks for free, coding is the"
        " correct choice, running the full pipeline of implement, self-test"
        " and a verified git commit. free only hands the prompt to the chosen"
        " agent and runs it, creating no git commit; reserve it for"
        " deliverables that are not code changes, such as running the tests"
        " to produce a report or doing research. The daemon must be running"
        " on the execution device. Without"
        " --provider/--model/--reasoning/--fast the agent keeps using the model"
        " the user last selected there (ZCode always pins its own account-plan"
        " model); a specified selection is persisted with the task, applied on"
        " every round including resumes, and validated against the target's"
        " live model catalog when it starts."
    ),
    options=(
        _value(
            "--cwd", "PATH", "Project root on the execution host (queue boundary).", required=True
        ),
        _value(
            "--agent",
            "AGENT",
            "Delegation target: codex, opencode, claude-code, antigravity, zcode"
            " or cursor.",
            required=True,
        ),
        _value(
            "--title",
            "TITLE",
            "Short summary of what this task should do, shown by task list/show."
            " Non-empty single line, fewer than 50 characters; whitespace runs"
            " collapse to one space before the length check.",
            required=True,
        ),
        _value(
            "--file", "FILE", "Read the plan text from this local file. The path"
            " string as typed is persisted with the task and shown by"
            " task list/show.",
        ),
        _value("--task", "TEXT", "Inline plan text (mutually exclusive with --file)."),
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
        _value(
            "--workflow",
            "WORKFLOW",
            "Delegation pipeline. Default coding: any task that may change code"
            " must use it; the agent implements, self-tests and lands a"
            " verified git commit. free runs the prompt without the commit"
            " stage and creates no git commit; use it only for deliverables"
            " that are not code changes, such as a test report or research.",
            default="coding",
        ),
        _value("--idempotency-key", "KEY", "Deduplicate retries of the same submission."),
        _value(
            "--provider",
            "PROVIDER",
            "Provider id for targets that have one (codex, opencode). Omit it"
            " unless the target needs an explicit provider.",
        ),
        _value(
            "--model",
            "MODEL",
            "Model id exactly as 'delegate models --agent AGENT' lists it"
            " (opencode takes provider/model). Omit to keep the agent's own"
            " current model.",
        ),
        _value(
            "--reasoning",
            "LEVEL",
            "Thinking strength as the target lists it (e.g. low, medium, high,"
            " xhigh, max). Omit to keep the model's default.",
        ),
        _flag(
            "--fast",
            "Request the fast speed tier where offered (codex, cursor);"
            " defaults to false.",
        ),
    ),
    examples=(
        "snow-agent delegate submit --cwd /workspace/repo --agent codex"
        " --title 'Fix login failure' --file ./plans/B.md",
        "snow-agent delegate submit --cwd /workspace/repo --agent opencode"
        " --title 'Verify split-brain handling' --task 'Plan text'",
        "snow-agent delegate submit --cwd /workspace/repo --agent codex --model gpt-6.1-sol"
        " --reasoning high --title 'Add feature B' --file ./plans/B.md",
        "snow-agent delegate submit --cwd /workspace/repo --agent cursor"
        " --model grok-4.7 --reasoning high --fast"
        " --title 'Migrate config loader' --task 'Plan text'",
        "snow-agent delegate submit --host main --cwd /workspace/repo --agent claude-code"
        " --title 'Resolve issue 123' --file ./plans/B.md --idempotency-key issue-123-B",
        "snow-agent delegate submit --cwd /workspace/repo --agent codex --workflow free"
        " --title 'Write test report' --task 'Run the tests and write report.md'",
    ),
    output=(
        "stdout: task id, title, host, project, state, queue position;"
        " --json: the full task view (task_id, seq, host, project, agent, workflow,"
        " state, stage, started_at, terminal_at, title, source_path, queue_position,"
        " blocked_by, session, plan_adjustments, validation, preflight_commits,"
        " commits, error, next_steps; model_selection_request when a"
        " provider/model/reasoning/fast selection was submitted)."
    ),
    errors=(
        ("daemon_not_running", "The task daemon on the execution device is not running."),
        (
            "daemon_unreachable",
            "The paired device's daemon could not be reached at its address.",
        ),
        (
            "pairing_ip_changed",
            "The calling device's IP changed since pairing; pair again.",
        ),
        (
            "pairing_rejected",
            "The paired device no longer serves this pairing; pair again.",
        ),
        (
            "ssh_transport_removed",
            "The host is a legacy SSH record and guides re-pairing.",
        ),
        (
            "unsupported_workflow",
            "Workflow must be coding or free.",
        ),
        ("unknown_agent", "The agent is not a delivered delegation target."),
        ("invalid_cwd", "The project path does not exist on the execution device."),
        ("invalid_task_input", "Empty, oversized or non-UTF-8 plan text."),
        (
            "invalid_task_title",
            "The --title is empty or reaches 50 characters after whitespace"
            " normalization.",
        ),
        ("idempotency_conflict", "The idempotency key was reused with different input."),
        (
            "model_selection_unsupported",
            "The target does not accept a task-level selection (zcode pins its"
            " own account-plan model).",
        ),
        (
            "model_option_unsupported",
            "The target has no provider dimension or fast tier for the given"
            " option.",
        ),
    ),
    side_effects=(
        "Persists the task on the execution device. coding then starts a"
        " worker that runs the agent and creates verified git commits. free"
        " starts a worker that runs the agent with the prompt and does not"
        " create a git commit."
    ),
    next_steps=(
        "snow-agent task list --cwd PATH",
        "snow-agent task show TASK_ID",
    ),
)

DELEGATE_TARGETS = _leaf(
    path=("delegate", "targets"),
    summary="List delegation targets usable on the execution device.",
    usage="snow-agent delegate targets [--host HOST]",
    details=(
        "A target is listed only when its adapter is delivered and the device"
        " passes its checks (binary, verified version baseline and login/"
        "credentials state). Missing targets carry an unavailable_reason"
        " instead of requiring extra diagnostics commands."
    ),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent delegate targets", "snow-agent delegate targets --host main --json"),
    output="stdout: one line per target; --json: {schema_version, ok, targets:[...]}.",
    errors=(("host_not_found", "The requested host is not registered."),),
    side_effects="None beyond read-only probes of installed agent binaries.",
    next_steps=("snow-agent delegate submit --cwd PATH --agent AGENT --file PLAN.md",),
)

DELEGATE_MODELS = _leaf(
    path=("delegate", "models"),
    summary="List one target's providers, models and thinking strengths.",
    usage="snow-agent delegate models --agent AGENT [--host HOST]",
    details=(
        "Reads the model catalog on the execution device and normalizes it:"
        " each provider group lists the model ids the target's own CLI"
        " consumes, the reasoning (thinking-strength) levels per model and"
        " whether the fast speed tier exists. The result is account-scoped --"
        " it reflects what the logged-in account can see at query time."
        " claude-code publishes no headless catalog (static --model/--effort"
        " surface only). zcode groups its catalog by Start Plan (resolved"
        " from live account balance entitlements) and Coding Plan (resolved"
        " from the connected Individual/Team plan and bundled builtin rules)"
        " with source, availability and Snow's automatic default rule; zcode"
        " still pins models automatically per task and rejects task-level"
        " selection options. For targets that accept task-level selection,"
        " use the returned ids verbatim in 'delegate submit'."
    ),
    options=(
        _value(
            "--agent",
            "AGENT",
            "Delegation target: codex, opencode, claude-code, antigravity,"
            " zcode or cursor.",
            required=True,
        ),
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=(
        "snow-agent delegate models --agent codex",
        "snow-agent delegate models --agent zcode",
        "snow-agent delegate models --agent cursor --json",
        "snow-agent delegate models --agent opencode --host main",
    ),
    output=(
        "stdout: provider/plan groups with model lines (reasoning levels, fast"
        " marker, plan source and availability status where applicable) and"
        " the resolved or recommended default; --json: {schema_version, ok,"
        " catalog:{agent, source, source_command, provider_mode,"
        " fast_supported, providers:[{provider, models:[{model, reasoning,"
        " default_reasoning, fast}], ...}], default, notes}}."
    ),
    errors=(
        ("unknown_agent", "The agent is not a delivered delegation target."),
        ("agent_binary_missing", "The target's CLI is not installed on the device."),
        (
            "agent_catalog_unavailable",
            "The native catalog could not be read (login or CLI state); the"
            " error carries the native diagnostic.",
        ),
        ("host_not_found", "The requested host is not registered."),
    ),
    side_effects="None; read-only catalog queries of the logged-in agents.",
    next_steps=(
        "snow-agent delegate submit --cwd PATH --agent AGENT --model MODEL"
        " --file PLAN.md",
    ),
)

TASK = CommandDecl(
    path=("task",),
    summary="Inspect and control delegated tasks.",
    usage="snow-agent task SUBCOMMAND [OPTIONS]",
    details=(
        "Tasks are persistent: list/show work after the caller disconnects."
        " The fixed queue is internal; same-project tasks run strictly in"
        " enqueue order. Failed executions retry a bounded number of times"
        " and then park in paused, which frees the queue: cancel, pause and"
        " delete share one stop flow that also rolls back the task's own"
        " uncommitted changes. Terminal history is archived after 20 entries"
        " and stays reachable through 'task list --type history' and"
        " 'task show'."
    ),
)

TASK_LIST = _leaf(
    path=("task", "list"),
    summary="List one page of tasks: the execution queue or the terminal history.",
    usage="snow-agent task list [--host HOST] [--cwd PATH] [--type TYPE]"
    " [--limit N] [--cursor CURSOR]",
    details=(
        "Two views selected by --type. queue (default): the live execution"
        " queue - queued, running, paused, blocked and unknown tasks in"
        " execution order, whoever runs first listed first; paused tasks"
        " line up after the waiting ones because resuming re-enqueues them"
        " at their project's tail. history: completed and cancelled tasks"
        " in creation order (seq, newest first), merged across the hot"
        " store and the archive; archived rows are marked and carry no"
        " queue position. Both views accept --cwd (normalized on the"
        " execution device). Default page size 10, maximum 20; --limit"
        " outside 1..20 and --type outside queue/history are structured"
        " parameter errors. history pages with a keyset cursor; queue"
        " pages by position because its order is live. The header shows the"
        " view name, page count and per-state summary above a horizontal rule."
        " Each task renders as a block separated by blank lines. The first"
        " line carries a display-only zero-padded ordinal (01..20, counted"
        " per page and regenerated on every listing; the task id stays the"
        " identity), a fixed-width state badge (tinted pill on TTY, '[state]'"
        " in plain text), and the task title ('(no title)' when absent) so"
        " all titles align on one column. The second line aligns beneath the"
        " title and joins task id, agent, stage (omitted for completed and"
        " never-started queued/preflight tasks), local time window (omitted"
        " when neither start nor end exists: 'MM-DD HH:MM → HH:MM (duration)'"
        " within one day, '→ MM-DD HH:MM' across days, 'MM-DD HH:MM → …'"
        " while running, '→ --' before end exists, '-- → MM-DD HH:MM' when"
        " only terminal exists), and '[archived]' with ' · '. The third line"
        " shows '↳ PATH' (the --file path string as typed) only when the task"
        " has one. The text output prints the full next-page command; --json"
        " adds pagination: {limit, has_more, next_cursor} and the served type."
    ),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
        _value("--cwd", "PATH", "Project root on the execution host to filter by."),
        _value(
            "--type", "TYPE", "List scope: 'queue' (default) or 'history'.", default="queue"
        ),
        _value(
            "--limit", "N", "Page size, 1-20 (default 10).", default="10"
        ),
        _value("--cursor", "CURSOR", "Page token from the previous list result."),
    ),
    examples=(
        "snow-agent task list --cwd /workspace/repo --json",
        "snow-agent task list --limit 20",
        "snow-agent task list --type history",
    ),
    output=(
        "stdout: view header with state summary and rule, one block per task"
        " (ordinal, fixed-width state badge, title; task id · agent · stage ·"
        " time window; '↳ PATH' when present) plus the next-page command;"
        " --json:"
        " {schema_version, ok, type, tasks:[{task_id, seq, host, project, agent,"
        " workflow, state, stage, started_at, terminal_at, title, source_path,"
        " archived?}], pagination:{limit, has_more, next_cursor}}."
    ),
    errors=(
        ("invalid_cwd", "The filter path does not exist on the execution device."),
        ("invalid_cursor", "The cursor is malformed or was issued for another view or filter."),
        ("invalid_option_value", "--limit is outside 1..20, or --type is not queue/history."),
    ),
    side_effects="None.",
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_SHOW = _leaf(
    path=("task", "show"),
    summary="Show one task's stage, results, session and blockers.",
    usage="snow-agent task show TASK_ID [--host HOST]",
    details=(
        "The unified progress and final-conclusion view: title (the caller's"
        " short summary, '--' when absent), state, stage, queue position,"
        " retry budget, blocking reason, validation command results,"
        " commit hashes per repository, and the native agent session with a"
        " viewing hint. start and end times render as MM-DD/HH:mm in the"
        " running CLI's local time ('--' before the moment exists or cannot"
        " be recovered; start = first execution, end = the terminal time)."
        " plan shows the plan path string submitted with --file, as typed"
        " ('--' for inline --task or legacy tasks; the internal snapshot path"
        " is never displayed). Hot tasks are shown first; a task id that only"
        " exists in the archive is shown with archived=true and its archive"
        " location. Paused tasks hold no queue slot: their queue_position and"
        " blocked_by are null and next_steps point at task resume."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id returned by delegate submit."),),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent task show t-0000000000000000 --json",),
    output=(
        "stdout: task summary; --json: {schema_version, ok, task_id, seq, host, project,"
        " agent, workflow, state, stage, started_at, terminal_at, title, source_path,"
        " queue_position, blocked_by, retry, session, plan_adjustments, validation,"
        " preflight_commits, commits, error, next_steps, archived?, archive_path?}."
    ),
    errors=(("task_not_found", "No task with this id exists on the execution device."),),
    side_effects="None.",
    next_steps=("snow-agent task resume TASK_ID", "snow-agent task pause TASK_ID"),
)

TASK_CANCEL = _leaf(
    path=("task", "cancel"),
    summary="Cancel a task; live tasks stop first, then cancel.",
    usage="snow-agent task cancel TASK_ID [--host HOST]",
    details=(
        "Cancelling shares the stop flow with pause and delete: the agent"
        " process groups are stopped, writes are verified ended, and this"
        " task's own uncommitted changes are rolled back programmatically"
        " (user changes that predate the task, other tasks' work and finished"
        " commits are kept). A queued, paused or review-state task without a"
        " live worker cancels immediately, even while the daemon is stopped."
        " Cancelling a completed task is accepted and records"
        " previous_state=completed while keeping its results and commits;"
        " cancelling a cancelled task is idempotent. When changes cannot be"
        " attributed (stopped before the rollback baseline was frozen, or the"
        " baseline drifted), the task stays in its current state with the"
        " request persisted and a structured stop_rollback_unsafe error; fix"
        " the workspace and run the same command again."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent task cancel t-0000000000000000",),
    output=(
        "stdout: cancellation result (cancelled_now, previous_state, note);"
        " --json: {schema_version, ok, ...}."
    ),
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Stops the task's agent process group and rolls back this task's"
        " uncommitted changes; finished git commits are never rewritten."
    ),
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_PAUSE = _leaf(
    path=("task", "pause"),
    summary="Pause a task: stop it, roll back its changes, free the queue.",
    usage="snow-agent task pause TASK_ID [--host HOST]",
    details=(
        "Pause uses the same stop flow as cancel: stop the agent groups,"
        " verify writes ended, roll back this task's uncommitted changes"
        " (foreign edits and finished commits are kept). The task then enters"
        " paused: it keeps its input, session and verified facts, holds no"
        " project queue slot and is never restarted automatically - later"
        " tasks of the same project run independently. A task whose retry"
        " budget was spent is also paused. Pausing an already paused task is"
        " idempotent; completed/cancelled tasks reject pause. When changes"
        " cannot be attributed, the same structured stop_rollback_unsafe error"
        " as cancel is returned and the request stays pending."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent task pause t-0000000000000000",),
    output="stdout: pause result; --json: {schema_version, ok, state, paused_now}.",
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("invalid_task_state", "The task is completed or cancelled."),
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Stops the task's agent process group and rolls back this task's"
        " uncommitted changes; the task releases its project queue slot."
    ),
    next_steps=("snow-agent task resume TASK_ID",),
)

TASK_DELETE = _leaf(
    path=("task", "delete"),
    summary="Delete a task in any state, or its archive; idempotent.",
    usage="snow-agent task delete TASK_ID [--host HOST]",
    details=(
        "Deletion runs the stop flow first for live tasks, then removes the"
        " task record, its attempts/reports/steps, its task directory and its"
        " scheduling entry - including any archive of it. The workspace, git"
        " commits and the agent's own native session library are never touched."
        " The idempotency key becomes a tombstone: resubmitting the same key"
        " returns task_deleted; a new key submits a new task. Deleting an"
        " unknown id succeeds with deleted=false so a lost HTTP response can"
        " be retried safely."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent task delete t-0000000000000000",),
    output="stdout: deletion result; --json: {schema_version, ok, deleted}.",
    errors=(
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Removes the task's rows, directories and archive; never modifies the"
        " project workspace or git history."
    ),
    next_steps=("snow-agent task list",),
)

TASK_RESUME = _leaf(
    path=("task", "resume"),
    summary="Verify a paused/blocked/unknown task and continue it.",
    usage="snow-agent task resume TASK_ID [--host HOST]",
    details=(
        "Resume first re-verifies recorded facts (processes stopped, reports,"
        " git baselines), then requeues the task at the current queue tail of"
        " its project - it never preempts a running task or jumps ahead of"
        " waiting ones, and its immutable history order (seq) is unchanged."
        " A fresh retry cycle opens: the same bounded budget as automatic"
        " retries applies again. It reuses the native session when one is"
        " still valid; without a session the implementation restarts from the"
        " immutable plan and verified facts, and a commit stage without a"
        " session opens a session that only reports the remaining commits."
        " Completed and cancelled tasks are never resumed; a queued or running"
        " task rejects resume. If a later task moved a repository off this"
        " task's frozen baseline, resume returns resume_not_ready and keeps"
        " the paused state untouched."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--host", "HOST", "Execution device: 'local' or a paired device.", default="local"
        ),
    ),
    examples=("snow-agent task resume t-0000000000000000",),
    output="stdout: resume verdict; --json: {schema_version, ok, state, stage, verification}.",
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("invalid_task_state", "The task is queued/running/completed/cancelled."),
        ("resume_not_ready", "Verification cannot continue the task yet."),
    ),
    side_effects=(
        "Requeues the task on the execution device at its project's queue"
        " tail; a worker continues the verified stage."
    ),
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_REPORT = _leaf(
    path=("task", "report"),
    summary="Stage report used by the delegated agent (task environment only).",
    usage="snow-agent task report TASK_ID --stage implemented|committed --evidence-file FILE",
    details=(
        "Run inside the active delegated task environment. TASK_ID is available as "
        "$SNOW_TASK_ID; $SNOW_TASK_DIR is the absolute task directory. Write a UTF-8 JSON "
        "object (at most 256 KiB) inside that directory and pass its absolute path. "
        "The CLI validates the report and Git state before returning accepted. "
        "On error, correct the indicated fields or workspace and retry in the same round.\n\n"
        "IMPLEMENTED (implementation round): schema_version: 1; summary: non-empty text "
        "describing the result; plan_adjustments: non-empty text describing review against "
        "current code and any implementation adjustments (say none if unnecessary); "
        "tests: non-empty text describing self-tests run and results; tests_passed: true; "
        "no_change: boolean, true exactly when all project repositories have no changes. "
        "Complete the plan, pass self-tests and update relevant tests/docs/instructions "
        "before reporting. Preserve plan goals, acceptance criteria and original file. "
        "Snow captures changed files and Git trees automatically. Successful reporting "
        "authorizes the commit stage.\n\n"
        "COMMITTED (commit round): schema_version: 1; commit_message: non-empty UTF-8 "
        "text, at most 64 KiB, accurately summarizing the current changes. Do not modify "
        "code or the plan. Reporting immediately commits the accepted implementation in "
        "each changed repository; the CLI records hashes automatically. For no-change "
        "tasks supply a message explaining the outcome; no empty commit is created. "
        "Do not run git commit yourself. Workspace content, HEAD and branch must still "
        "match the accepted implementation. A failed multi-repository report may have "
        "committed earlier repositories: fix the error and retry; completed repositories "
        "are checked and skipped. Identical accepted reports return the same receipt; "
        "different content in an already accepted round is rejected."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--stage", "STAGE", "implemented or committed.", required=True
        ),
        _value(
            "--evidence-file", "FILE", "Evidence JSON inside the task directory.",
            required=True,
        ),
    ),
    examples=(
        "mkdir -p \"$SNOW_TASK_DIR/products\"",
        "printf '%s\\n' '{\"schema_version\":1,\"summary\":\"Implemented the plan\","
        "\"plan_adjustments\":\"Reviewed current code; none needed\","
        "\"tests\":\"pytest: all passed\",\"tests_passed\":true,\"no_change\":false}'"
        " > \"$SNOW_TASK_DIR/products/implemented.json\"",
        'snow-agent task report "$SNOW_TASK_ID" --stage implemented'
        ' --evidence-file "$SNOW_TASK_DIR/products/implemented.json"',
        "printf '%s\\n' '{\"schema_version\":1,\"commit_message\":\"feat: implement the plan\"}'"
        " > \"$SNOW_TASK_DIR/products/committed.json\"",
        'snow-agent task report "$SNOW_TASK_ID" --stage committed'
        ' --evidence-file "$SNOW_TASK_DIR/products/committed.json"',
    ),
    output="stdout: acceptance receipt; --json: {schema_version, ok, status, receipt_id}.",
    errors=(
        ("report_env_missing", "Run outside a delegated task environment."),
        ("task_ipc_unreachable", "The execution round is not running."),
        ("stale_attempt", "The token or round no longer matches."),
        ("invalid_stage", "The stage cannot be reported in this round."),
        ("report_conflict", "A different report for this round already exists."),
        ("invalid_evidence", "Fix the named missing/invalid evidence field and retry."),
        ("change_list_mismatch", "no_change disagrees with actual Git changes."),
        ("commit_precondition_failed", "Workspace or HEAD changed since acceptance."),
        ("repository_set_changed", "The project repository set changed."),
        ("git_failed", "A Git operation or hook failed; fix it and retry."),
    ),
    side_effects=("Persists accepted evidence; committed reports stage and commit the accepted "
                  "changes on the execution device before returning success."),
    next_steps=("snow-agent task show TASK_ID",),
)

DAEMON = CommandDecl(
    path=("daemon",),
    summary="Run the delegation scheduler on this device.",
    usage="snow-agent daemon SUBCOMMAND",
    details=(
        "One daemon instance per user schedules the task queue. It owns no task"
        " truth: stopping it stops scheduling only; running workers keep their"
        " project locks and finish their agent rounds."
    ),
)

DAEMON_START = _leaf(
    path=("daemon", "start"),
    summary="Start the task daemon, optionally listening for paired devices.",
    usage="snow-agent daemon start [--port PORT]",
    details=(
        "Starts the scheduler in the background and returns once it is ready."
        " Already running is reported as such. The daemon recovers interrupted"
        " tasks on start. With --port it also listens on the local network"
        " for pairing and paired delegation calls, and prints every usable"
        " http://<ip>:<port> address (all of this device's LAN addresses)."
        " Without --port it serves this device only. Stopping the daemon"
        " stops serving; established pairings persist and work again after"
        " the next 'daemon start --port'."
    ),
    options=(
        _value(
            "--port",
            "PORT",
            "LAN port to listen on, e.g. 8801; omit to serve this device only.",
        ),
    ),
    examples=(
        "snow-agent daemon start",
        "snow-agent daemon start --port 8801",
        "snow-agent daemon start --port 8801 --json",
    ),
    output=(
        "stdout: pid and started state, plus the listening addresses with"
        " --port; --json: {schema_version, ok, started, pid, listening,"
        " port, addresses}."
    ),
    errors=(
        ("daemon_start_failed", "The daemon process did not become ready."),
        ("daemon_port_in_use", "The requested port is not available on this machine."),
    ),
    side_effects=(
        "Runs a background scheduler process on this device; with --port it"
        " accepts pairing and paired delegation calls from the local network."
    ),
    next_steps=(
        "snow-agent daemon status",
        "snow-agent delegate submit ...",
        "On the calling device: snow-agent host pair http://<this-ip>:<port> NAME",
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
        " --json: {schema_version, ok, running, pid, tasks, active}."
    ),
    side_effects="None.",
    next_steps=("snow-agent daemon start", "snow-agent task list"),
)

AGENT = CommandDecl(
    path=("agent",),
    summary="Run the built-in agent against configured models and a workspace.",
    usage="snow-agent agent SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent answers from one configured model and works inside"
        " one workspace directory with the Glob, Grep, Read and Write file"
        " tools; existing files are never overwritten. The model configuration"
        " is resolved from --config, then SNOW_AGENT_CONFIG_DIR/models.yaml,"
        " then ~/.snow-agent/models.yaml; it holds manual 'models' entries and"
        " provider sections saved by 'agent setup' or the TUI setup wizard."
        " Non-interactive callers can list catalog providers with 'agent"
        " providers', configure a provider and fetch its models with 'agent"
        " setup --provider ID --api-key-stdin' (passing the key on stdin), and"
        " run tasks with 'agent run'. Running 'snow-agent' with no arguments"
        " opens this agent's TUI in an interactive terminal."
    ),
)

AGENT_PROVIDERS = _leaf(
    path=("agent", "providers"),
    summary="List model providers from the models.dev catalog.",
    usage="snow-agent agent providers [--filter QUERY] [--refresh]",
    details=(
        "Loads the models.dev provider catalog (cached under the configuration"
        " directory for offline reuse; --refresh forces a fresh download and"
        " SNOW_AGENT_CATALOG_URL overrides the endpoint) and lists every"
        " provider that exposes an API base URL. Use the returned provider id"
        " with 'snow-agent agent setup --provider ID --api-key-stdin'."
    ),
    options=(
        _value(
            "--filter",
            "QUERY",
            "Case-insensitive substring matched against provider id or display name.",
        ),
        _flag(
            "--refresh",
            "Force a fresh download of the provider catalog instead of using the cache.",
        ),
    ),
    examples=(
        "snow-agent agent providers",
        "snow-agent agent providers --filter zhipu --json",
    ),
    output=(
        "stdout: one line per provider (id, name, protocol, base_url, env_var);"
        " --json: {schema_version, ok, count, providers:[{id, name, protocol,"
        " api_base, env_var, doc_url}]}."
    ),
    errors=(
        (
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded and no cached copy exists.",
        ),
    ),
    side_effects=(
        "Downloads and caches provider-catalog.json under the user configuration"
        " directory when the cache is missing or stale."
    ),
    next_steps=(
        "snow-agent agent setup --provider zhipu --api-key-stdin",
        "snow-agent agent setup --provider zhipu --api-key-stdin --dry-run --json",
    ),
)

AGENT_SETUP = _leaf(
    path=("agent", "setup"),
    summary="Configure a model provider non-interactively, fetch its models and save models.yaml.",
    usage=(
        "snow-agent agent setup --provider ID [--base-url URL]"
        " [--protocol openai|anthropic] [--name NAME] [--default-model MODEL]"
        " [--config PATH] [--api-key-stdin | --api-key-file PATH] [--dry-run]"
    ),
    details=(
        "Non-interactive equivalent of the first-run TUI setup wizard. Looks up"
        " --provider ID in the models.dev catalog to prefill base_url, protocol"
        " and display name (or configures a custom endpoint when --base-url URL"
        " is supplied). The API key is read from standard input (--api-key-stdin)"
        " or referenced from a key file (--api-key-file PATH); secrets are never"
        " accepted as command-line arguments and never appear in output or logs."
        " Connects to the provider's model listing endpoint (enriched with"
        " catalog reasoning metadata, falling back to the catalog model list"
        " when the endpoint has no listing route). With --dry-run, reports the"
        " discovered models without writing models.yaml; otherwise atomically"
        " merges the provider section into models.yaml (mode 0600)."
    ),
    options=(
        _value(
            "--provider",
            "ID",
            "Catalog provider id (from 'agent providers') or a custom provider slug.",
            required=True,
        ),
        _value(
            "--base-url",
            "URL",
            "API base URL (HTTPS, or plain HTTP for loopback hosts). Defaults to"
            " the catalog provider's base URL; required for custom endpoints.",
        ),
        _value(
            "--protocol",
            "PROTOCOL",
            "Protocol: openai or anthropic. Defaults to the catalog provider's"
            " protocol, or openai for custom endpoints.",
        ),
        _value(
            "--name",
            "NAME",
            "Optional display label for the provider.",
        ),
        _value(
            "--default-model",
            "MODEL",
            "Model id to set as default_model (bare upstream id or"
            " '<provider>/<model>'). Defaults to the first discovered model.",
        ),
        _value(
            "--config",
            "PATH",
            "Path to a models.yaml file; overrides the default location.",
        ),
        _flag(
            "--api-key-stdin",
            "Read the single-line API key from standard input.",
        ),
        _value(
            "--api-key-file",
            "PATH",
            "Path to a file holding the single-line API key (saved as"
            " api_key_file instead of inline api_key).",
        ),
        _flag(
            "--dry-run",
            "Fetch and list the provider's models without writing models.yaml.",
        ),
    ),
    examples=(
        "snow-agent agent setup --provider zhipu --api-key-stdin",
        "snow-agent agent setup --provider zhipu --api-key-stdin --dry-run --json",
        "snow-agent agent setup --provider zhipu --default-model glm-4.7 --api-key-stdin --json",
        "snow-agent agent setup --provider my-vllm --protocol openai"
        " --base-url http://127.0.0.1:8000/v1 --api-key-stdin",
    ),
    output=(
        "stdout: provider summary, discovered models and saved config path;"
        " --json: {schema_version, ok, saved, config_path, provider:{id, name,"
        " protocol, base_url}, default_model, source, models:[{id, selection_id,"
        " name, reasoning, reasoning_options}]}."
    ),
    errors=(
        ("invalid_provider_id", "The --provider value is not a valid provider slug."),
        (
            "provider_not_found",
            "The provider is not in the catalog and no --base-url was given.",
        ),
        (
            "provider_catalog_unavailable",
            "The provider catalog could not be loaded to resolve the provider.",
        ),
        (
            "model_protocol_unsupported",
            "The --protocol value is not openai or anthropic.",
        ),
        (
            "model_config_invalid",
            "The base URL or existing models.yaml is invalid.",
        ),
        (
            "model_api_key_invalid",
            "No valid single-line API key was provided via stdin or --api-key-file.",
        ),
        (
            "model_auth_failed",
            "The provider endpoint rejected the credentials while listing models.",
        ),
        (
            "model_rate_limited",
            "The provider endpoint rate limited the model listing request.",
        ),
        (
            "model_request_failed",
            "The provider endpoint could not be reached and no catalog fallback exists.",
        ),
        ("model_list_empty", "The provider endpoint returned no models."),
        (
            "model_not_found",
            "The requested --default-model is not served by the provider.",
        ),
    ),
    side_effects=(
        "Contacts the provider's model listing endpoint (and the models.dev"
        " catalog when needed). Unless --dry-run is set, atomically writes the"
        " provider section to models.yaml (mode 0600)."
    ),
    next_steps=(
        "snow-agent agent models",
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
    ),
)

AGENT_MODELS = _leaf(
    path=("agent", "models"),
    summary="List the configured agent models (offline).",
    usage="snow-agent agent models [--config PATH]",
    details=(
        "Reads only the model configuration metadata: selection id, provider,"
        " protocol, upstream model id and the default flag. Provider model ids"
        " are namespaced as '<provider id>/<model id>'. Key files are not read"
        " and no network access happens."
    ),
    options=(
        _value(
            "--config", "PATH", "Path to a models.yaml file; overrides the default location."
        ),
    ),
    examples=(
        "snow-agent agent models",
        "snow-agent agent models --json",
        "snow-agent agent models --config ./llm/models.yaml",
    ),
    output=(
        "stdout: one line per model (id, provider, protocol, upstream model id,"
        " default marker) plus the config path; --json:"
        " {schema_version, ok, models:[{id, provider, provider_name, protocol,"
        " model, reasoning, default}], config_path}."
    ),
    errors=(
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_config_empty", "The models.yaml defines no models."),
    ),
    side_effects="None; reads the model configuration file only.",
    next_steps=(
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent chat",
    ),
)

AGENT_CHAT = _leaf(
    path=("agent", "chat"),
    summary="Open the interactive agent TUI with an explicit configuration.",
    usage="snow-agent agent chat [--config PATH] [--model ID] [--cwd PATH]",
    details=(
        "Starts the same TUI as running 'snow-agent' with no arguments, with an"
        " explicit model configuration, model id and workspace. Needs an"
        " interactive terminal; non-interactive callers (or --json /"
        " --no-input) get a structured error pointing at 'agent run' and"
        " 'agent setup'. Inside the TUI, '/model' opens a model picker grouped"
        " by provider and, for models with reasoning options, a"
        " thinking-intensity picker; switching models preserves the current"
        " conversation history. '/connect' runs the same guided setup as a"
        " modal wizard: it saves another provider (catalog pick or custom"
        " endpoint) into the models.yaml this session loaded, refreshes the"
        " '/model' list and protects the config file and new key paths, while"
        " the current model and conversation stay untouched until the user"
        " switches. '/help' lists the slash commands and any other"
        " '/' input is sent to the model as regular text. On the first run,"
        " when no model configuration exists yet, a guided setup runs first:"
        " pick a provider from the models.dev catalog (or a custom endpoint),"
        " confirm the base URL and API key, fetch the provider's model list"
        " and save it to models.yaml; quitting that wizard exits with code 0."
    ),
    options=(
        _value(
            "--config", "PATH", "Path to a models.yaml file; overrides the default location."
        ),
        _value(
            "--model",
            "ID",
            "Model configuration id to start with"
            " (default: default_model or the first entry).",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in"
            " (default: the current directory).",
        ),
    ),
    examples=(
        "snow-agent agent chat",
        "snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo",
    ),
    output="stdout and stderr: the interactive TUI (no structured output).",
    errors=(
        (
            "agent_chat_not_interactive",
            "The terminal is not interactive or --json/--no-input was requested.",
        ),
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_not_found", "The --model id is not defined in the configuration."),
        (
            "provider_catalog_unavailable",
            "The guided setup could not load the provider catalog (no network"
            " and no cached copy).",
        ),
        ("invalid_workspace", "The --cwd path is not an existing directory."),
        (
            "tool_execution_failed",
            "A workspace tool call raised unexpectedly during a chat turn;"
            " the TUI renders the failure and re-enables input.",
        ),
    ),
    side_effects=(
        "None beyond the interactive session's own workspace writes; the"
        " first-run setup writes models.yaml (and caches the provider catalog)"
        " under the configuration directory."
    ),
    next_steps=("snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",),
)

AGENT_RUN = _leaf(
    path=("agent", "run"),
    summary="Run one foreground agent task and print the final answer.",
    usage="snow-agent agent run --task TEXT [--config PATH] [--model ID] [--cwd PATH]",
    details=(
        "Consumes the same turn events as the TUI but renders only the final"
        " answer and the files the turn created. In --json mode stdout carries"
        " exactly one result object; failed or cancelled turns return the"
        " error envelope with the created files in details."
    ),
    options=(
        _value("--task", "TEXT", "Task text for one agent turn.", required=True),
        _value(
            "--config", "PATH", "Path to a models.yaml file; overrides the default location."
        ),
        _value(
            "--model",
            "ID",
            "Model configuration id to run (default: default_model or the"
            " first entry).",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in"
            " (default: the current directory).",
        ),
    ),
    examples=(
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna"
        " --task 'List the markdown files under notes/'",
    ),
    output=(
        "stdout: the final answer, then a created-files summary (text mode);"
        " --json: {schema_version, ok, model:{id, provider, model}, reply,"
        " files}."
    ),
    errors=(
        ("invalid_task_input", "The --task text is empty."),
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_config_empty", "The models.yaml defines no models."),
        ("model_not_found", "The --model id is not defined in the configuration."),
        (
            "model_api_key_invalid",
            "The entry's key file is missing, blank or still contains a newline.",
        ),
        ("invalid_workspace", "The --cwd path is not an existing directory."),
        ("turn_in_progress", "A turn is already running in this session."),
        (
            "turn_cancelled",
            "The turn was cancelled; created files are in the error details.",
        ),
        ("model_auth_failed", "The provider endpoint rejected the credentials."),
        ("model_rate_limited", "The provider endpoint rate limited the request."),
        ("model_request_failed", "The model request failed before an answer."),
        (
            "model_stream_interrupted",
            "The response stream ended without a complete assistant message.",
        ),
        ("model_request_timeout", "The model response exceeded the request timeout."),
        (
            "model_request_limit",
            "The turn hit the per-turn model request limit without an answer.",
        ),
        (
            "tool_execution_failed",
            "A tool call raised unexpectedly; the turn stopped with the"
            " conversation restored and created files in the error details.",
        ),
    ),
    side_effects=(
        "The model may create new files inside the workspace directory via the"
        " Write tool; existing files are never overwritten."
    ),
    next_steps=("snow-agent agent chat",),
)

HOST = CommandDecl(
    path=("host",),
    summary=HOST.summary,
    usage=HOST.usage,
    details=HOST.details,
    subcommands=(HOST_PAIR, HOST_LIST, HOST_SHOW, HOST_REMOVE, HOST_PAIRED, HOST_UNPAIR),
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

DELEGATE = CommandDecl(
    path=("delegate",),
    summary=DELEGATE.summary,
    usage=DELEGATE.usage,
    details=DELEGATE.details,
    subcommands=(DELEGATE_SUBMIT, DELEGATE_TARGETS, DELEGATE_MODELS),
)

TASK = CommandDecl(
    path=("task",),
    summary=TASK.summary,
    usage=TASK.usage,
    details=TASK.details,
    subcommands=(
        TASK_LIST,
        TASK_SHOW,
        TASK_CANCEL,
        TASK_PAUSE,
        TASK_DELETE,
        TASK_RESUME,
        TASK_REPORT,
    ),
)

DAEMON = CommandDecl(
    path=("daemon",),
    summary=DAEMON.summary,
    usage=DAEMON.usage,
    details=DAEMON.details,
    subcommands=(DAEMON_START, DAEMON_STOP, DAEMON_STATUS),
)

AGENT = CommandDecl(
    path=("agent",),
    summary=AGENT.summary,
    usage=AGENT.usage,
    details=AGENT.details,
    subcommands=(AGENT_PROVIDERS, AGENT_SETUP, AGENT_MODELS, AGENT_CHAT, AGENT_RUN),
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
    subcommands=(
        HELP,
        INIT,
        SKILL,
        UPGRADE,
        HOST,
        COMMAND,
        EXEC,
        DELEGATE,
        TASK,
        DAEMON,
        AGENT,
    ),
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
