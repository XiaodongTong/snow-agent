---
name: skill-creator
description: >-
  Create a new skill or update an existing one for the snow-agent built-in
  agent. Use when the user asks to create a skill, capture a repeated
  workflow as a skill, or change a skill's instructions, name or description.
---

# skill-creator

A skill is a directory holding a `SKILL.md` - YAML frontmatter (`name`,
`description`) followed by Markdown instructions - plus optional supporting
files. Snow discovers skills from `<workspace>/.agents/skills/` (project) and
`<config-dir>/skills/` (global; `snow-agent config path` prints the config
directory). The session's skill list names the skills now in effect with
their source and `SKILL.md` path.

There is no skill tool: write and change skill files with the file tools,
like any other file.

## 1. Shape the skill

- Start from the user's actual task: the situation to handle, the steps worth
  reusing and what a correct result looks like. Reuse what the user showed or
  what this session already worked out; ask one focused question when the
  trigger or the scope is still unclear instead of inventing a workflow.
- One skill, one recurring job. Different triggers, inputs or results belong
  in separate skills.
- Location, as the user chose it: `project` (the default, shared through the
  repository) or `global` (personal, all projects on this device).
- `name`: the directory name and the frontmatter `name`, a slug of lowercase
  letters, digits, `.`, `_`, `-` (1-64 characters, starting with a letter or
  digit), e.g. `release-notes`. It becomes the `/<name>` command.
- `description`: one or two plain sentences stating what the skill does and
  the situations that should trigger it; name what not to use it for when a
  close confusion exists. It is the only text seen before loading, so it
  decides whether the skill is picked.

## 2. Write the files

- Create the directory first: `mkdir -p <skills-root>/<name>` with Bash - Write
  needs an existing parent directory.
- Write `SKILL.md` with Write. The body holds the reusable procedure: numbered
  steps, the constraints that matter, what to ask before acting and what
  "done" looks like. Name the existing tools that carry out each step; a
  skill instructs, it grants no tools. Keep it under about 200 lines and move
  depth into supporting files.
- Add supporting files only where they earn their place, and say in
  `SKILL.md` when to read or run each one by its path relative to the skill
  directory:
  - `references/` for detail consulted on demand,
  - `assets/` for templates to copy,
  - `scripts/` for deterministic steps that instructions plus the existing
    tools cannot carry out reliably.
- `references/skill-format.md` sums up the format and the discovery rules.

## 3. Update an existing skill

Read the current `SKILL.md` and the files it references first. Change only
what the request needs: Edit for targeted changes, Write for a rewrite. Keep
the name, the description and the body consistent after the change, remove
files that are no longer referenced, and rename a skill only when asked
(directory and frontmatter `name` together).

## 4. Verify

- Read `SKILL.md` back: the frontmatter opens the file, `name` equals the
  directory name, `description` is non-empty, and the body says what to do.
- Glob the skill directory: every file referenced from `SKILL.md` exists.
- Run the instructions against the user's real task, or a representative
  one, and fix what fails or stays ambiguous.
- Report the name, the location and the source. The skill is live at once:
  the user can run `/<name>` in `agent chat`, and it joins the skill list of
  the next session.
