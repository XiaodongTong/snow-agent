"""General command declarations."""

from __future__ import annotations

from .types import ArgDecl, _flag, _leaf, _value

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
        "arguments, installs to every external target (codex, opencode, claude-code, "
        "antigravity, zcode, and Grok Build via cursor, grok or grok-build). These three "
        "names share the Grok Build adapter. Codex and the three Grok Build names share "
        "~/.agents/skills/snow/SKILL.md; each selected agent is still reported, and "
        "shared_with names the other supported agents on that path. The CLI remains "
        "fully usable without this Skill. Snow already includes it."
    ),
    arguments=(
        ArgDecl(
            name="AGENT",
            help=(
                "Delegation agent id to install into: codex, opencode, claude-code, "
                "antigravity, zcode, cursor, grok, or grok-build. Use snow to locate the"
                " built-in Skill. "
                "Codex and the three Grok Build names share "
                "~/.agents/skills/snow/SKILL.md."
            ),
            required=False,
            variadic=True,
        ),
    ),
    examples=(
        "snow-agent skill",
        "snow-agent skill grok",
        "snow-agent skill claude-code",
        "snow-agent skill codex opencode",
        "snow-agent skill --json",
    ),
    output=(
        "stdout: one line per selected agent with path and status; a shared path "
        "appends '; shared with <agent>'. "
        "--json: {schema_version, ok, installations:[{agent, path, status, shared_with}]}. "
        "status is created, updated or builtin (snow, no write). shared_with lists the"
        " other supported agents "
        "that use the same path (empty when the path is not shared), including agents "
        "not selected in this call."
    ),
    errors=(
        ("unknown_agent", "An AGENT value is not a delivered delegation target."),
        (
            "skill_target_unsupported",
            "The agent is a delegation target without a verified Skill install location.",
        ),
    ),
    side_effects=(
        "Creates or overwrites <agent-skills-root>/snow/SKILL.md under the user home. "
        "Each distinct path is written once per invocation. "
        "claude-code: ~/.claude/skills; "
        "codex and the Grok Build names (cursor, grok, grok-build): ~/.agents/skills; "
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
        "installs use that tool's upgrade command, except that a uv tool install "
        "pinned to an exact version is reinstalled with snow-agent@latest. An "
        "editable checkout, a local "
        "or VCS install, and a one-shot uvx run are left unchanged. --check only "
        "reports the comparison. snow and snow-agent are the same command. "
        "The version check follows curl's proxy environment: https_proxy if set, "
        "otherwise all_proxy, skipping hosts in no_proxy. When none of those "
        "variables are set, it uses the operating-system proxy. TLS verification "
        "stays enabled and trusts what the installers trust: the operating-system "
        "certificate store, plus the CA bundles named by SSL_CERT_FILE, "
        "SSL_CERT_DIR, PIP_CERT, pip's cert setting, REQUESTS_CA_BUNDLE, or "
        "CURL_CA_BUNDLE. upgrade_check_failed details.reason is the underlying "
        "error with URL userinfo removed; when this install can be upgraded in "
        "place, its next steps also give the installer's own upgrade command."
    ),
    options=(_flag("--check", "Report the latest PyPI release and do not install anything."),),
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

SHELL_INIT = _leaf(
    path=("shell-init",),
    summary="Print shell functions that keep the shell where the chat ended.",
    usage="snow-agent shell-init",
    details=(
        "Prints a snippet for zsh and bash. Evaluated in the shell startup file,"
        " it wraps snow and snow-agent: when the interactive chat ends in"
        " another workspace than it started in (for example after /project),"
        " the shell changes to that directory once the command returns. The"
        " command's exit status is kept, and nothing changes when the chat"
        " stayed in its starting workspace. The chat reports the directory by"
        " writing it to the private temporary file the wrapper names in"
        " SNOW_AGENT_EXIT_CWD_FILE. Other shells are not supported."
    ),
    examples=(
        'eval "$(snow-agent shell-init)"   # in ~/.zshrc or ~/.bashrc',
        "snow-agent shell-init --json",
    ),
    output="stdout: the shell snippet; --json: {schema_version, ok, script}.",
    side_effects=(
        "None here. Once installed, every snow command creates and removes one"
        " private temporary file under TMPDIR."
    ),
    next_steps=(
        'Add eval "$(snow-agent shell-init)" to ~/.zshrc or ~/.bashrc, then open a'
        " new shell.",
    ),
)
