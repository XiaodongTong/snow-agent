"""Shell wrapper that keeps the shell where the interactive chat ended.

A child process cannot change its parent shell's working directory, so the
handoff goes through a file: ``snow shell-init`` prints functions that wrap
``snow`` and ``snow-agent``, name a private temporary file through
``EXIT_CWD_FILE_ENV`` and ``cd`` to the directory written there. The chat
reports its final workspace with :func:`handoff_exit_cwd`.
"""

from __future__ import annotations

import os
from pathlib import Path

EXIT_CWD_FILE_ENV = "SNOW_AGENT_EXIT_CWD_FILE"

SHELL_SNIPPET = """\
# snow-agent shell-init: keep the shell where the chat ended (see /project).
__snow() {
  local __snow_name="$1" __snow_report="" __snow_dir="" __snow_code=0
  shift
  __snow_report="$(command mktemp -q "${TMPDIR:-/tmp}/snow-agent.XXXXXX")" || __snow_report=""
  if [ -n "$__snow_report" ]; then
    @EXIT_CWD_FILE_ENV@="$__snow_report" command "$__snow_name" "$@"
  else
    command "$__snow_name" "$@"
  fi
  __snow_code=$?
  if [ -n "$__snow_report" ]; then
    if [ -s "$__snow_report" ]; then
      __snow_dir="$(head -n 1 "$__snow_report")"
      [ -d "$__snow_dir" ] && cd "$__snow_dir"
    fi
    command rm -f "$__snow_report"
  fi
  return "$__snow_code"
}
snow() { __snow snow "$@"; }
snow-agent() { __snow snow-agent "$@"; }
""".replace("@EXIT_CWD_FILE_ENV@", EXIT_CWD_FILE_ENV)


def handoff_exit_cwd(started: Path, final: Path) -> None:
    """Report the workspace a chat ended in to the ``shell-init`` wrapper.

    Called once the chat TUI has returned. Nothing happens unless the wrapper
    asked for a report through ``EXIT_CWD_FILE_ENV`` and the chat left the
    workspace it started in; only an existing regular file is written.
    """
    target = os.environ.get(EXIT_CWD_FILE_ENV)
    if not target or final == started:
        return
    try:
        report = Path(target)
        if report.is_file():
            report.write_text(f"{final}\n", encoding="utf-8")
    except OSError:
        pass
