"""Target-side execution entry (phase 1): a static POSIX sh wrapper.

The wrapper text is a constant; every execution-specific value (correlation
id, optional cwd, target argv) arrives as positional parameters, and the
target runs via ``"$@"`` — no ``eval``, no user input concatenated into the
script body. The wrapper reports preparation failures and the target exit
code as stderr control records (see :mod:`snow_agent.core.controlproto`) and
always waits for the foreground target.
"""

from __future__ import annotations

from collections.abc import Sequence

from .shellencode import join, quote

WRAPPER_SCRIPT = """\
# snow-agent target-side wrapper v1.
# Params: $1 = correlation id, $2 = cwd ("" = target default), $3.. = target argv.
# Reports outcome on stderr via control records; runs the target in the foreground.
__snow_cid=$1
__snow_dir=$2
shift 2
__snow_ctl() {
  printf '__SNOW_CTL__/1 %s %s %s\\n' "$__snow_cid" "$1" "$2" >&2
}
if [ "$#" -eq 0 ]; then
  __snow_ctl prep exec
  exit 125
fi
if [ -n "$__snow_dir" ]; then
  if ! cd "$__snow_dir" >/dev/null 2>&1; then
    __snow_ctl prep cwd
    exit 125
  fi
fi
case "$1" in
  */*)
    if [ ! -x "$1" ]; then
      __snow_ctl prep exec
      exit 125
    fi
    ;;
  *)
    if ! command -v "$1" >/dev/null 2>&1; then
      __snow_ctl prep exec
      exit 125
    fi
    ;;
esac
"$@"
__snow_status=$?
__snow_ctl exit "$__snow_status"
exit "$__snow_status"
"""

WRAPPER_NAME = "snow-agent-wrapper"


def build_remote_command(correlation_id: str, cwd: str | None, argv: Sequence[str]) -> str:
    """Assemble the full remote command string for the SSH transport.

    The result is one shell command: ``sh -c <wrapper> <name> <cid> <cwd>
    <argv...>`` with every value quoted by the central encoder.
    """
    parts = [
        "sh",
        "-c",
        quote(WRAPPER_SCRIPT),
        WRAPPER_NAME,
        quote(correlation_id),
        quote(cwd or ""),
    ]
    parts.extend(quote(arg) for arg in argv)
    return join(parts)
