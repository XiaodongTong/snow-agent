---
name: snow
description: >-
  Use for task_config.yaml, default delegation models, plan access and fallback
  ({{DELEGATION_AGENT_PROSE}}), or explicit requests to delegate work,
  hand off background tasks, manage delegated tasks, or create and inspect
  independent Snow chat sessions.
---

# snow

Submit a task only when the user explicitly requests delegation or a
background handoff. Direct coding requests stay in the current workspace.
Inspecting tasks or drafting a plan does not authorize submission.
The coding workflow manages its own Git commits. Delegation does not
authorize the caller to stage or commit files manually.

The local `snow` / `snow-agent` CLI has two names for the same entrypoint.
Discover its flags and workflows with layered `--help`.

## Independent local chats

When the user explicitly asks for a separate conversation, use
`snow agent sessions create "PROMPT" --json` in the requested workspace.
Return the session_id and `/resume ID` to the user. The new chat runs in
Auto with a fresh context and shares workspace files. Include any needed
instructions in the prompt. Use the same Snow installation and configuration
directory as the current chat.

Use `snow agent sessions list --json` and `snow agent sessions show ID --json`
to check progress. Add `--messages` for saved messages when requested.
Use `snow agent sessions send ID "TEXT"` for an authorized follow-up,
`--steer` for a correction, and `snow agent sessions stop ID` only when asked
to interrupt execution. Leaving via `ctrl+d` or `/exit` and pressing `y`
keeps the chat working in the background.

## Default delegation models (task_config.yaml)

For questions about task config, model priority or plan access, inspect only.
Configuration alone does not authorize a task, a daemon start or a test prompt.
Run these on the execution device using the same Snow installation and config
directory as the executor. Substitute the requested harness for `zcode`.

1. `snow-agent delegate config --agent zcode --json` shows `task_config.path`,
   the YAML `key`, ordered `entries`, supported fields and an example. The
   usual path is `~/.snow-agent/task_config.yaml`. Use the returned path.
2. `snow-agent delegate models --agent zcode --json` lists the native catalog.
   Read `catalog.providers[].models[]`. Copy the exact `model` ID. Only set
   `effort` (a `reasoning` level), `fast: true` or `provider` when requested
   and supported. For OpenCode, combine the group and ID as `provider/model`.
   Preserve new IDs the user supplies and flag uncertain support.
3. When asked to change defaults, read the file and edit only that key, keeping
   other entries and comments. Create the file if absent. Order candidates
   first to last. Use `[]` to restore the native default. Rerun step 1 to
   verify the order and syntax. One-task overrides belong on `delegate submit`.

Example structure with placeholder IDs:

```yaml
opencode:
  - {model: provider-a/model-a, effort: high}
  - {model: provider-b/model-b}
```

For **ZCode**, report each group's `plan` and `availability` separately.
Start Plan (体验套餐, `start-plan`) grants change over time. When `available`,
list models except those with `usable: false`. Report `no_entitlement` or
`quota_exhausted` as the current status. A failed lookup leaves access unknown.
`known_models` are catalog candidates only. For a `connected` individual
(个人套餐, `individual-coding-plan`) or team (`team-coding-plan`) Coding Plan,
the models are candidates with unverified quota. Recheck when offers change.
Use only `model` and optional `effort` for ZCode. A model may route to Coding
Plan if Start Plan lacks a grant. Model order cannot enforce trial-only use.

## Delegation targets

These `--agent` values are supported for `delegate submit`:

{{DELEGATION_AGENT_BULLETS}}

`grok`, `grok-build`, and `cursor` all select the same Grok Build target.

For an authorized handoff, `snow-agent delegate targets` checks readiness.
It can send a ZCode test prompt and consume quota. Use `delegate models` for
catalog questions.

Omit model options unless the user asks for an override. The execution device
tries the agent's entries in `task_config.yaml` in order. With an empty or
missing list, the agent uses its native default. Any explicit model option
bypasses the list.

To delegate to the built-in Snow Agent, use `--agent snow`. Its native default
is the execution device's last saved model and thinking level.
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
3. `snow-agent task --help` — list / show / append / cancel / pause / delete /
   resume / report
4. `snow-agent daemon status` — check the execution host's daemon locally.
   Starting a daemon requires explicit user authorization. If it is stopped
   and startup is unauthorized, report the blocker.
5. Prefer `--json` when you need structured output

Layered `--help` is the source of truth for arguments, errors, and next steps.

When the user adds or corrects an instruction after submission, use
`snow-agent task append TASK_ID --message "..." [--host HOST]` for `snow` and
`zcode`. This preserves the work in progress. Do not pause and resubmit to
make a correction. Check `task show TASK_ID --json` for pending instructions.

## Explicit coding delegation

For delegated coding work (`--workflow coding`, also the default when `--workflow` is
omitted), the delegating agent's work is done when the task is successfully
submitted: run `snow-agent delegate submit`, take the returned task ID, and
continue. When there are multiple coding tasks to delegate, submit the
remaining ones directly instead of waiting, then report the successfully
submitted task IDs to the user. A task ID confirms submission only. It is
not evidence that the requested changes have landed.

After submission, do not track, poll, or wait for the target agent to finish,
and do not automatically run `snow-agent task list` or `snow-agent task show`
to check progress. Keep using the `task` commands when the user asks to check
or manage delegated tasks.
