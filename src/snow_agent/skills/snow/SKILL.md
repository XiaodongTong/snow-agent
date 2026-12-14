---
name: snow
description: >-
  Delegate coding work to other agents via the snow-agent CLI. Use when the
  user asks to hand off a plan or task to another coding agent
  ({{DELEGATION_AGENT_PROSE}}), or to check or manage snow-agent delegated
  tasks.
---

# snow

Use the local `snow` / `snow-agent` CLI (same entrypoint), run through your
shell tool, to delegate work to other coding agents and, when the user asks,
to check or manage those tasks. Do not invent flags or workflows from
memory—discover them with layered `--help`.

## Delegation targets

These `--agent` values are supported for `delegate submit`:

{{DELEGATION_AGENT_BULLETS}}

`grok`, `grok-build`, and `cursor` all select the same Grok Build target.

Confirm what is actually usable on the current device with
`snow-agent delegate targets`.

To delegate to the built-in Snow Agent, use `--agent snow`. Omit model
options to use the execution device's last saved model and thinking level.
For a requested override, use `snow-agent delegate models --agent snow --json`
locally on the execution device and pass the configured id as
`--model`. For example:

```sh
snow-agent delegate submit --agent snow --cwd "$PWD" --title "Fix login" --file plan.md --json
```

Keep each plan file self-contained. Describe the work, its constraints, and
acceptance criteria. Never put delegation instructions, target Agent or model
selection, or the choice of Snow workflow in the plan. Set those separately
when submitting the task.

Always pass `--title` when submitting: distill what the task should do into
one line of fewer than 50 characters. The title is the primary label shown by
`task list` and `task show`, so it must state the need itself, not the file
name.

When `--cwd` is a worktree or branch created only to isolate the agent, also
pass `--deliver-from` as the original workspace that is checked out on the
branch which should receive the commits. Snow reads that checkout at submit
time. A branch name is not accepted. Without `--deliver-from`, the branch
checked out at `--cwd` is the delivery branch, including a linked worktree
on a named branch. Do not submit an isolation directory alone and expect the
result to land on the branch you started from.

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

## Coding work: submit, then move on

For coding work (`--workflow coding`, also the default when `--workflow` is
omitted), the delegating agent's work is done when the task is successfully
submitted: run `snow-agent delegate submit`, take the returned task ID, and
continue. When there are multiple coding tasks to delegate, submit the
remaining ones directly instead of waiting, then report the successfully
submitted task IDs to the user.

After submission, do not track, poll, or wait for the target agent to finish,
and do not automatically run `snow-agent task list` or `snow-agent task show`
to check progress. Keep using the `task` commands when the user asks to check
or manage delegated tasks.
