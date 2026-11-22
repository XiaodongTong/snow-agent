---
name: snow
description: >-
  Delegate coding work to other agents via the snow-agent CLI. Use when the
  user asks to hand off a plan or task to another coding agent
  ({{DELEGATION_AGENT_PROSE}}), or to check or manage snow-agent delegated
  tasks.
---

# snow

Use the local `snow` / `snow-agent` CLI (same entrypoint) to delegate work to
other coding agents and to track those tasks. Do not invent flags or workflows
from memory—discover them with layered `--help`.

## Delegation targets

These `--agent` values are supported for `delegate submit`:

{{DELEGATION_AGENT_BULLETS}}

Confirm what is actually usable on the current device with
`snow-agent delegate targets`.

Keep each plan file self-contained. Describe the work, its constraints, and
acceptance criteria. Never put delegation instructions, target Agent or model
selection, or the choice of Snow workflow in the plan. Set those separately
when submitting the task.

## How to call

1. `snow-agent --help` — top-level capabilities
2. `snow-agent delegate --help`, then `snow-agent delegate submit --help` —
   submit a plan
3. `snow-agent task --help` — list / show / cancel / pause / delete /
   resume / report
4. `snow-agent daemon --help` — ensure the task daemon is running on the
   execution host
5. Prefer `--json` when you need structured output

Layered `--help` is the source of truth for arguments, errors, and next steps.
