"""Resources command declarations."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _leaf, _value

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
            "How long to wait for confirmation, e.g. 30s, 5m or bare seconds (default: 10m).",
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
    errors=(("host_not_found", "No device with this name is registered."),),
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
            "--host",
            "HOST",
            "Execution host; only the built-in 'local' is accepted.",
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
    output=("stdout: confirmation; --json: {schema_version, ok, command:{name, host, bin, cwd}}."),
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
    next_steps=("snow-agent command add NAME --host local --bin EXECUTABLE",),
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
    subcommands=(HOST_PAIR, HOST_LIST, HOST_SHOW, HOST_REMOVE, HOST_PAIRED, HOST_UNPAIR),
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
    subcommands=(
        COMMAND_ADD,
        COMMAND_LIST,
        COMMAND_SHOW,
        COMMAND_CHECK,
        COMMAND_RUN,
        COMMAND_REMOVE,
    ),
)
