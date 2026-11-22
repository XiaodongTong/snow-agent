# SKILL.md format reference

A skill directory holds one `SKILL.md` and optional companion folders.

## SKILL.md

```markdown
---
name: my-skill
description: >-
  One or two sentences in third person naming when to use this skill.
---

# my-skill

Instructions the agent follows after loading this skill.
```

- The frontmatter sits between two `---` lines at the very top and is YAML.
- `name` must equal the directory name: lowercase letters, digits, `.` `_`
  `-`, 1-64 characters, starting with a letter or digit.
- `description` is required and is the only text visible before loading -
  write it as a trigger condition, not a summary ("Use when the user asks
  to...", not "This skill is about...").
- The body is plain Markdown instructions: numbered steps, constraints, and
  the definition of done. Reference companion files by relative path.

## Companion files

- `references/` - deeper documentation loaded on demand through the Skill
  tool's `file` parameter.
- `scripts/`, `examples/` - naming conventions for bundled material.
- Paths must stay inside the skill directory; `.env`-style names are never
  exposed.

## Layers

Discovered from three roots with priority project > global > builtin:

1. `<workspace>/.agents/skills/` (project)
2. `<config-dir>/skills/` (global; default `~/.snow-agent/skills/`)
3. shipped builtin skills (including `snow`, `skill-creator`, `plan-drafting`)

A same-named skill in a higher layer masks the lower one. Damaged skill
directories (bad frontmatter, unreadable file) are skipped with a diagnostic;
they never break the session.
