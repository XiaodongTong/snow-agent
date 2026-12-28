"""Non-invasive probe: ``command check``.

The probe runs through the execution core and never starts a business program
or sends it parameters such as ``--version``. It verifies path resolution
only; business login state is always out of scope. Commands execute on this
device; a command still pointing at a remote host reports the structured
re-pair or delegation guidance instead of probing anything.
"""

from __future__ import annotations

import os

from .config import ConfigStore
from .errors import SnowError
from .execution import execute
from .models import ExecutionRequest
from .platform_proc import resolve_program

PROBE_TIMEOUT_S = 15.0

# $1 = configured bin. Prints the resolved path on success, exits 3 otherwise.
CHECK_SCRIPT = """\
# snow-agent command check probe: resolves one executable without running it.
case "$1" in
  */*)
    if [ -x "$1" ]; then
      printf '%s\\n' "$1"
      exit 0
    fi
    ;;
  *)
    __snow_resolved=$(command -v "$1" 2>/dev/null) && {
      printf '%s\\n' "$__snow_resolved"
      exit 0
    }
    ;;
esac
exit 3
"""


def _looks_like_path(value: str) -> bool:
    """Whether a probe's reported resolution looks like one resolved path."""
    if not value or len(value) > 1024:
        return False
    if value != value.strip() or any(char.isspace() for char in value):
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in value)


def _require_local_command(cmd, data) -> None:
    """Commands run locally; a remote host gives the removal guidance."""
    if cmd.host == "local":
        return
    found = next((host for host in data.hosts if host.name == cmd.host), None)
    if found is not None and found.transport == "ssh":
        raise SnowError(
            "ssh_transport_removed",
            f"Command {cmd.name!r} still points at host {cmd.host!r}, a legacy"
            " SSH record; SSH cross-device execution was removed.",
            next_steps=(
                "On the target device start the listener:"
                " 'snow-agent daemon start --port <port>'.",
                f"Then pair from here:"
                f" 'snow-agent host pair http://<target-ip>:<port> {cmd.host}'",
                " or re-register the command with --host local.",
            ),
        )
    raise SnowError(
        "remote_exec_unsupported",
        f"Command {cmd.name!r} points at host {cmd.host!r}; commands execute"
        " on this device only.",
        next_steps=(
            f"Re-register it with 'snow-agent command add {cmd.name}"
            " --host local --bin EXECUTABLE'.",
            f"For work on that device, delegate:"
            f" 'snow-agent delegate submit --host {cmd.host} ...'.",
        ),
    )


def check_command(name: str, *, store: ConfigStore | None = None) -> dict:
    """Resolve a registered command's executable locally without running it."""
    effective_store = store or ConfigStore()
    data = effective_store.load()
    cmd = next((item for item in data.commands if item.name == name), None)
    if cmd is None:
        raise SnowError(
            "command_not_found",
            f"Command {name!r} is not registered.",
            next_steps=(
                "Run 'snow-agent command list' to see registered commands.",
                "Register it with 'snow-agent command add <alias>"
                " --host local --bin <executable>'.",
            ),
        )
    _require_local_command(cmd, data)

    if os.name == "nt":
        missing = cmd.cwd is not None and not os.path.isdir(cmd.cwd)
        resolved = None if missing else resolve_program(cmd.bin, cmd.cwd)
        verdict = "pass" if resolved else "fail"
        next_steps = []
        error = None
        if missing:
            error = SnowError("cwd_not_found", "Working directory not found.").to_dict()
            next_steps.append("Fix the configured --cwd; it does not exist on this machine.")
        elif not resolved:
            error = SnowError(
                "remote_executable_not_found", "The executable could not be resolved locally.",
                next_steps=("Check --bin, PATH and PATHEXT.",),
            ).to_dict()
    else:
        result = execute(
            ExecutionRequest(
                host=cmd.host,
                argv=("/bin/sh", "-c", CHECK_SCRIPT, "snow-check", cmd.bin),
                cwd=cmd.cwd,
                timeout=PROBE_TIMEOUT_S,
            ),
            capture=True,
            store=effective_store,
        )

        verdict = "unknown"
        resolved: str | None = None
        error = result.error
        next_steps: list[str] = []

        if result.execution == "finished":
            if result.exit_code == 0:
                verdict = "pass"
                stripped = (result.stdout or "").strip()
                first_line = stripped.splitlines()[0] if stripped else ""
                resolved = first_line if _looks_like_path(first_line) else None
            else:
                verdict = "fail"
                error = SnowError(
                    "remote_executable_not_found",
                    "The executable for this command could not be resolved locally.",
                    next_steps=(
                        "Check the --bin value with 'snow-agent command show'.",
                        "Register an absolute path if the program is not on the"
                        " interactive PATH.",
                        "Run 'snow-agent command check' again after adjusting the"
                        " configuration.",
                    ),
                ).to_dict()
        elif result.execution == "not_started":
            verdict = "fail"
            if (result.error or {}).get("code") == "cwd_not_found":
                next_steps.append(
                    "Fix the configured --cwd; it does not exist on this machine."
                )
            else:
                next_steps.append(
                    "This machine lacks /bin/sh;"
                    " snow-agent requires a POSIX shell for its execution entry."
                )
        else:
            next_steps.append(
                "The check could not run; inspect the error and retry."
            )

    return {
        "schema_version": 1,
        "ok": verdict == "pass",
        "command": cmd.name,
        "host": cmd.host,
        "bin": cmd.bin,
        "cwd": cmd.cwd,
        "result": verdict,
        "resolved_path": resolved,
        "error": error,
        "next_steps": next_steps,
    }
