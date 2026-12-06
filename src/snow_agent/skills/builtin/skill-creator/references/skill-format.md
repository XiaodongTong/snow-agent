# SKILL.md format reference

A skill directory holds one `SKILL.md` and optional supporting files.

## SKILL.md

```markdown
---
name: my-skill
description: >-
  One or two sentences stating what the skill does and when to use it.
---

# my-skill

Instructions the agent follows after loading this skill.
```

- The frontmatter sits between two `---` lines at the very top and is YAML.
- `name` must equal the directory name: lowercase letters, digits, `.`, `_`,
  `-`, 1-64 characters, starting with a letter or digit.
- `description` is required and is the only text visible before loading -
  write it as a trigger condition, not a summary ("Use when the user asks
  to...", not "This skill is about...").
- The body is plain Markdown instructions: numbered steps, constraints, and
  the definition of done. Reference supporting files by relative path.
- `SKILL.md` may be a symlink to a regular file kept elsewhere, for example
  when a repository keeps the text under `skills/<name>.md` and links to it.
  A broken or looping link, or a link to anything but a readable regular
  file, makes the skill skipped.

## Supporting files

- `references/` - detail consulted on demand.
- `assets/` - templates to copy.
- `scripts/` - deterministic steps to run.
- Read or run them by path relative to the skill directory. An explicit
  `/<skill-name>` request states that directory; otherwise it is the parent
  of the `SKILL.md` path from the skill list.

## Discovery

Three roots with priority project > global > builtin:

1. `<workspace>/.agents/skills/` (project)
2. `<config-dir>/skills/` (global; default `~/.snow-agent/skills/`)
3. shipped builtin skills (including `snow`, `skill-creator`, `plan-drafting`)

A same-named skill in a higher layer masks the lower one. Damaged skill
directories (bad frontmatter, unreadable file, broken symlink) are skipped
with a diagnostic; they never break the session.

## Use

- A request that matches a skill's description: the agent reads `SKILL.md`
  and follows it.
- `/<skill-name> [ARGS]` in `agent chat`, or `--task '/<skill-name> ARGS'`
  with `agent run`: Snow loads the body for that task and hands the text
  after the command to the model as the request.
