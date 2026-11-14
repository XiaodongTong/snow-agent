"""Non-invasive probes: ``host test`` and ``command check``.

Both probes run through the execution core and never start a business program
or send it parameters such as ``--version``. They verify transport, shell and
path resolution only; business login state is always out of scope.
"""

from __future__ import annotations

from .config import ConfigStore
from .errors import SnowError
from .execution import execute
from .models import ExecutionRequest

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

_HOST_NOT_FOUND_STEPS = (
    "Run 'snow-agent host list' to see registered hosts.",
    "Register it with 'snow-agent host add <alias> --ssh DESTINATION'.",
)


def _looks_like_path(value: str) -> bool:
    """Whether a probe's reported resolution looks like one resolved path.

    Remote startup output can pollute stdout; only a single sane token is
    claimed as the resolved path, otherwise no path is reported.
    """
    if not value or len(value) > 1024:
        return False
    if value != value.strip() or any(char.isspace() for char in value):
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in value)


def _host_or_raise(store: ConfigStore, alias: str):
    for host in store.load().hosts:
        if host.name == alias:
            return host
    raise SnowError(
        "host_not_found",
        f"Host {alias!r} is not registered.",
        next_steps=_HOST_NOT_FOUND_STEPS,
    )


def test_host(alias: str, *, store: ConfigStore | None = None) -> dict:
    """Check connection, /bin/sh, basic execution and stdout cleanliness.

    Any structured record from the wrapper proves transport and non-interactive
    authentication; an exit record proves the probed program ran. Results are
    reported per check and never interpreted as business login success.
    """
    effective_store = store or ConfigStore()
    _host_or_raise(effective_store, alias)

    checks: list[dict] = []
    error: dict | None = None
    next_steps: list[str] = []

    first = execute(
        ExecutionRequest(host=alias, argv=("true",), timeout=PROBE_TIMEOUT_S),
        capture=True,
        store=effective_store,
    )

    def add_check(name: str, result: str, detail: str | None = None) -> None:
        checks.append({"name": name, "result": result, "detail": detail})

    if first.execution == "unknown":
        add_check("connection", "unknown", "No result record came back from the target.")
        add_check("bin_sh", "unknown", None)
        add_check("basic_execution", "unknown", None)
        add_check("stdout_clean", "unknown", None)
        error = first.error
        next_steps.extend(
            (
                "Verify the host is reachable and the SSH credentials work:"
                " run 'ssh <destination> true' manually.",
                "Confirm the host key is trusted in known_hosts;"
                " snow-agent never accepts unknown host keys.",
                "Then re-run 'snow-agent host test'.",
            )
        )
        status = "unknown"
    else:
        # Any structured record proves the connection and non-interactive auth.
        add_check("connection", "pass", None)
        second = execute(
            ExecutionRequest(host=alias, argv=("/bin/sh", "-c", "exit 0"), timeout=PROBE_TIMEOUT_S),
            capture=True,
            store=effective_store,
        )
        if second.execution == "finished":
            add_check("bin_sh", "pass", None)
            if first.execution == "finished":
                add_check("basic_execution", "pass", None)
            else:
                add_check(
                    "basic_execution",
                    "pass",
                    "Default PATH lookup failed for 'true'; basic execution verified via /bin/sh.",
                )
        else:
            add_check("bin_sh", "fail", "/bin/sh is not available on the target host.")
            add_check("basic_execution", "fail", None)
            next_steps.append(
                "Ensure /bin/sh exists on the target host;"
                " snow-agent requires a POSIX shell for its execution entry."
            )
        polluted = (first.stdout or "") != "" or (second.stdout or "") != ""
        if polluted:
            add_check(
                "stdout_clean",
                "fail",
                "Remote startup scripts print to stdout; command results would be polluted.",
            )
            next_steps.append(
                "Remove or redirect stdout output from the SSH startup scripts on the target "
                "(for example in .profile, .bash_profile or /etc/profile)."
            )
        else:
            add_check("stdout_clean", "pass", None)
        status = "fail" if any(check["result"] == "fail" for check in checks) else "pass"

    return {
        "schema_version": 1,
        "ok": status == "pass",
        "host": alias,
        "status": status,
        "checks": checks,
        "error": error,
        "next_steps": next_steps,
    }


def check_command(name: str, *, store: ConfigStore | None = None) -> dict:
    """Resolve a registered command's executable on its host without running it."""
    effective_store = store or ConfigStore()
    data = effective_store.load()
    cmd = next((item for item in data.commands if item.name == name), None)
    if cmd is None:
        raise SnowError(
            "command_not_found",
            f"Command {name!r} is not registered.",
            next_steps=(
                "Run 'snow-agent command list' to see registered commands.",
                "Register it with 'snow-agent command add <alias> --host <host>"
                " --bin <executable>'.",
            ),
        )
    if cmd.host != "local" and not any(host.name == cmd.host for host in data.hosts):
        raise SnowError(
            "host_not_found",
            f"Host {cmd.host!r} referenced by command {name!r} is not registered.",
            next_steps=_HOST_NOT_FOUND_STEPS,
        )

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
                "The target could not resolve the executable for this command.",
                next_steps=(
                    "Check the --bin value with 'snow-agent command show'.",
                    "Register an absolute path if the program is not on the SSH session PATH.",
                    "Run 'snow-agent command check' again after adjusting the configuration.",
                ),
            ).to_dict()
    elif result.execution == "not_started":
        verdict = "fail"
        error_code = (result.error or {}).get("code")
        stage = (result.error or {}).get("details", {}).get("stage")
        if stage == "cwd" or error_code in ("remote_cwd_unavailable", "cwd_not_found"):
            next_steps.append(
                "Fix the configured --cwd; it is not available on the target host."
            )
        else:
            next_steps.append(
                "The target lacks /bin/sh;"
                " snow-agent requires a POSIX shell for its execution entry."
            )
    else:
        next_steps.append("Run 'snow-agent host test' to check connection and authentication.")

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
