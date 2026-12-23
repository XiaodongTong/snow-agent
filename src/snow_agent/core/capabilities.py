"""Unified capability declarations.

The root assembles the command families in CLI order. Their declarations
serve the parser, text help and JSON capability objects (see
:mod:`snow_agent.core.help`), so a command's human help and its structured
contract can never drift apart. Frontends may read the declarations directly
instead of spawning the CLI to read help.
"""

from __future__ import annotations

from .command_declarations.agent import AGENT
from .command_declarations.browser import BROWSER
from .command_declarations.daemon import DAEMON
from .command_declarations.delegation import DELEGATE, TASK
from .command_declarations.general import HELP, INIT, SKILL, UPGRADE
from .command_declarations.job import JOB
from .command_declarations.ops import CONFIG, DOCTOR
from .command_declarations.resources import COMMAND, EXEC, HOST
from .command_declarations.types import ArgDecl as ArgDecl
from .command_declarations.types import CommandDecl as CommandDecl
from .command_declarations.types import OptDecl as OptDecl
from .command_declarations.types import _flag

PLANNED_COMMANDS = (
    "mcp",
)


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
        BROWSER,
        JOB,
        CONFIG,
        DOCTOR,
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
