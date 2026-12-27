"""Browser automation command declarations (``snow browser`` / ``snow-agent browser``)."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

BROWSER_SETUP = _leaf(
    path=("browser", "setup"),
    summary="Bootstrap Node LTS (if needed), managed @playwright/cli and default config.",
    usage=(
        "snow-agent browser setup [--no-install-node] [--install-browser]"
        " [--force] [--json]"
    ),
    details=(
        "Detects system Node.js >= 20 on PATH or downloads a verified portable"
        " Node LTS archive into <config_dir>/runtime/node/ (unless"
        " --no-install-node is set). Installs @playwright/cli locally into"
        " <config_dir>/tools/playwright-cli/ without touching global npm, and"
        " writes <config_dir>/browser/cli.config.json preferring system Chrome"
        " or Microsoft Edge. Downloads Playwright's bundled Chromium only when"
        " --install-browser is passed or no system Chrome/Edge is detected."
    ),
    options=(
        _flag(
            "--no-install-node",
            "Fail instead of downloading managed Node LTS when system node < 20.",
        ),
        _flag(
            "--install-browser",
            "Install Playwright's bundled Chromium even if system Chrome/Edge exists.",
        ),
        _flag(
            "--force",
            "Reinstall managed @playwright/cli and regenerate cli.config.json.",
        ),
    ),
    examples=(
        "snow-agent browser setup",
        "snow-agent browser setup --no-install-node --json",
        "snow-agent browser setup --install-browser",
    ),
    output=(
        "stdout: runtime, CLI, system browser and config summary; --json:"
        " {schema_version, ok, node, playwright_cli, system_browsers,"
        " preferred_channel, config_path, browser_installed, actions}."
    ),
    errors=(
        ("browser_node_required", "Node.js >= 20 is missing and --no-install-node was set."),
        ("browser_unsupported_platform", "Automatic Node download is unsupported on this OS/arch."),
        ("browser_download_failed", "Downloading the Node LTS archive or SHASUMS256 failed."),
        ("browser_node_checksum_mismatch", "Downloaded Node archive SHA-256 did not match."),
        ("browser_cli_install_failed", "Local npm install of @playwright/cli failed."),
        ("browser_install_failed", "Installing Playwright's bundled Chromium failed."),
    ),
    side_effects=(
        "Creates managed runtime/tool/config directories under the Snow configuration"
        " directory; never modifies the user's git workspace or global npm."
    ),
    next_steps=(
        "snow-agent browser status",
        "snow-agent browser connect",
        "snow-agent browser run -- open https://example.com",
    ),
)

BROWSER_STATUS = _leaf(
    path=("browser", "status"),
    summary="Report Node, @playwright/cli, system browsers, attach targets and sessions.",
    usage="snow-agent browser status [--json]",
    details=(
        "Inspects system/managed Node.js, system/managed playwright-cli,"
        " installed Chrome/Edge channels, live attachable browser targets"
        " (via playwright-cli list --all when installed) and managed session"
        " artifact directories under <config_dir>/browser/sessions/. Strictly"
        " read-only: never creates files or installs anything."
    ),
    examples=(
        "snow-agent browser status",
        "snow-agent browser status --json",
    ),
    output=(
        "stdout: structured status lines for Node, playwright-cli, browsers,"
        " attach targets and sessions; --json: {schema_version, ok, ready,"
        " node, playwright_cli, system_browsers, config, live_probe,"
        " sessions_dir, sessions}."
    ),
    side_effects="None (read-only).",
    next_steps=(
        "snow-agent browser setup",
        "snow-agent browser connect",
        "snow-agent browser run -- open https://example.com",
    ),
)

BROWSER_CONNECT = _leaf(
    path=("browser", "connect"),
    summary="Guide and wait to attach your real Chrome/Edge with full login state.",
    usage=(
        "snow-agent browser connect [--mode auto|cdp|extension] [--wait DURATION]"
        " [--session NAME] [--json]"
    ),
    details=(
        "Probes playwright-cli list --all for a live attachable real browser"
        " (Chrome/Edge with remote debugging enabled at"
        " chrome://inspect/#remote-debugging, or the Playwright Bridge"
        " extension). If already attachable, attaches immediately and records"
        " session state. While waiting, tries to open the Chrome/Edge remote"
        " debugging settings once if needed, gives authorization guidance and"
        " polls up to --wait. Use --wait 0s to skip waiting and settings."
    ),
    options=(
        _value(
            "--mode",
            "MODE",
            "Attachment strategy: auto | cdp | extension.",
            default="auto",
        ),
        _value(
            "--wait",
            "DURATION",
            "How long to wait for a browser to become attachable, e.g. 60s or 0s.",
            default="60s",
        ),
        _value(
            "--session",
            "NAME",
            "Browser session name to attach.",
            default="default",
        ),
    ),
    examples=(
        "snow-agent browser connect",
        "snow-agent browser connect --mode cdp --wait 30s",
        "snow-agent browser connect --wait 0s --json",
    ),
    output=(
        "stderr: setup instructions while polling; stdout: attached mode,"
        " channel and session dir; --json: {schema_version, ok, connected,"
        " mode, channel, attach_arg, session, session_dir, bootstrapped}."
    ),
    errors=(
        ("invalid_option_value", "Invalid --mode value."),
        ("invalid_duration", "Invalid --wait duration."),
        ("invalid_browser_session", "Invalid --session name."),
        ("browser_not_attachable", "No attachable browser was found (--wait 0s)."),
        ("browser_connect_timeout", "No attachable browser became ready before --wait expired."),
    ),
    side_effects=(
        "Bootstraps managed @playwright/cli if missing, attaches a session to"
        " the user's browser and records state under <config_dir>/browser/sessions/."
        " May open a settings tab. Only the user can enable debugging."
    ),
    next_steps=(
        "snow-agent browser run -- snapshot",
        "snow-agent browser status",
    ),
)

BROWSER_RUN = _leaf(
    path=("browser", "run"),
    summary="Run a browser action in the user's existing Chrome or Edge by default.",
    usage=(
        "snow-agent browser run [--session NAME] [--attach auto|cdp|extension|none]"
        " [--isolated] [--json] [--] [ARGS...]"
    ),
    details=(
        "Executes @playwright/cli in <config_dir>/browser/sessions/<session>/"
        " so snapshots (.yml) and screenshots (.png) never pollute the user's"
        " git workspace. Bootstraps managed Node/@playwright/cli lazily on"
        " first run. With --attach auto (default), browser actions require a"
        " live Chrome/Edge connection via CDP or extension. If unavailable,"
        " use browser connect and retry in the same session. Open creates a"
        " new tab in the attached browser. Only use --isolated or --attach none"
        " for an explicitly requested separate browser with its own session name."
        " Refuses close/close-all while attached to real Chrome so the user's"
        " browser is never terminated. Place playwright-cli flags (such as"
        " --headed or --full-page) after '--'."
    ),
    arguments=(
        ArgDecl(
            name="ARGS",
            help="playwright-cli subcommand and positional arguments (or pass after '--').",
            required=False,
            variadic=True,
        ),
    ),
    options=(
        _value(
            "--session",
            "NAME",
            "Managed session name (isolates artifacts under browser/sessions/NAME).",
            default="default",
        ),
        _value(
            "--attach",
            "MODE",
            "Real-browser attach mode: auto | cdp | extension | none.",
            default="auto",
        ),
        _flag(
            "--isolated",
            "Force an isolated browser session (equivalent to --attach none).",
        ),
    ),
    examples=(
        "snow-agent browser run -- open https://example.com",
        "snow-agent browser run -- tab-list",
        "snow-agent browser run -- snapshot",
        "snow-agent browser run -- screenshot --full-page",
    ),
    output=(
        "stdout: playwright-cli output plus session/mode/artifact paths;"
        " --json: {schema_version, ok, mode, attached, session, session_dir,"
        " exit_code, stdout, stderr, artifacts, bootstrapped}."
    ),
    errors=(
        ("invalid_arguments", "Missing command or incompatible session or launch options."),
        ("invalid_option_value", "Invalid --attach value."),
        ("invalid_browser_session", "Invalid --session name."),
        (
            "browser_not_attachable",
            "No real browser connection is ready for auto, cdp or extension.",
        ),
        (
            "browser_attached_close_blocked",
            "close/close-all was refused while attached to the user's real browser.",
        ),
        ("browser_command_timeout", "playwright-cli did not finish within the timeout."),
    ),
    side_effects=(
        "May lazily bootstrap managed runtime/CLI, run browser actions and"
        " write session artifacts under <config_dir>/browser/sessions/<session>/."
    ),
    next_steps=(
        "snow-agent browser run -- snapshot",
        "snow-agent browser run -- screenshot",
        "snow-agent browser clean",
    ),
)

BROWSER_CLEAN = _leaf(
    path=("browser", "clean"),
    summary="Delete temporary browser session artifact directories safely.",
    usage="snow-agent browser clean [--session NAME] [--all] [--json]",
    details=(
        "Removes temporary session artifact directories under"
        " <config_dir>/browser/sessions/ (default session when neither"
        " --session nor --all is passed). Never closes the user's real Chrome."
    ),
    options=(
        _value("--session", "NAME", "Specific session directory to remove."),
        _flag("--all", "Remove all session artifact directories."),
    ),
    examples=(
        "snow-agent browser clean",
        "snow-agent browser clean --session default",
        "snow-agent browser clean --all --json",
    ),
    output=(
        "stdout: removed session names; --json: {schema_version, ok,"
        " sessions_dir, removed, missing, removed_count}."
    ),
    errors=(
        ("invalid_arguments", "Both --session and --all were specified."),
        ("invalid_browser_session", "Invalid --session name."),
    ),
    side_effects="Deletes artifact directories under <config_dir>/browser/sessions/ only.",
    next_steps=("snow-agent browser status",),
)

BROWSER = CommandDecl(
    path=("browser",),
    summary="Managed @playwright/cli browser automation with real-Chrome login reuse.",
    usage="snow-agent browser SUBCOMMAND [OPTIONS]",
    details=(
        "Manages a workspace-clean @playwright/cli runtime with optional"
        " portable Node LTS bootstrap, guided real-Chrome attachment for login"
        " state reuse, isolated artifact directories under the Snow config"
        " directory, and safety guards that never close the user's browser."
    ),
    examples=(
        "snow-agent browser status",
        "snow-agent browser setup",
        "snow-agent browser connect",
        "snow-agent browser run -- open https://example.com",
    ),
    next_steps=(
        "snow-agent browser status",
        "snow-agent browser run --help",
    ),
    subcommands=(
        BROWSER_SETUP,
        BROWSER_STATUS,
        BROWSER_CONNECT,
        BROWSER_RUN,
        BROWSER_CLEAN,
    ),
)
