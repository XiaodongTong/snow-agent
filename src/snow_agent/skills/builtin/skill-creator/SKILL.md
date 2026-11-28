---
name: skill-creator
description: >-
  Guide the user to design and create a well-formed skill for the snow-agent
  built-in agent. Use when the user asks to create a skill, capture a repeated
  workflow as a skill, or asks how skills are structured.
---

# skill-creator

Create skills the built-in agent can discover and load. A skill is one
directory holding a `SKILL.md` (YAML frontmatter + Markdown instructions) and
optional companion files (`references/`, `scripts/`, `examples/`).

## 1. Design before writing

- **One skill, one recurring job.** Name the trigger situation precisely; a
  skill is only loaded when the request matches its description.
- **Pick the layer with the user**: `project` writes to
  `<workspace>/.agents/skills/<name>/` (shared via the project) and `global`
  writes to `<config-dir>/skills/<name>/` (all projects on this device).
  Default to `project` unless the user asks for a personal, cross-project
  skill.
- Skills instruct, they do not grant new tools: only describe workflows the
  current tools (Glob/Grep/Read/Write/Edit/Bash, WebFetch/WebSearch, Skill,
  SkillCreate, Snow) can carry out.

## 2. Write SKILL.md with SkillCreate

Build the full document and pass it to `SkillCreate` (`name`, `target`,
`content`). Requirements:

- Frontmatter starts the file, fenced by `---` lines, and holds:
  - `name`: equal to the directory name; a slug of lowercase letters, digits,
    `.` `_` `-`, 1-64 characters, starting with a letter or digit.
  - `description`: one or two sentences in third person ("Use when...")
    naming the trigger situation - this is the only text seen before loading.
- The body after the frontmatter is the instruction set: numbered steps,
  concrete constraints, and what "done" looks like. Keep it under ~200 lines;
  move depth into companion files and reference them by relative path.

Companion files go through the same call's `files` list, e.g.
`{"path": "references/spec.md", "content": "..."}`. Paths stay inside the
skill directory; `.env`-style names and `SKILL.md` itself are refused.

## 3. Verify

After `SkillCreate` returns, confirm `discoverable` is true, then load the
new skill once with the `Skill` tool to prove the text reads back correctly.
Tell the user where the skill landed and how to trigger it.
