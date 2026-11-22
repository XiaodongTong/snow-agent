---
name: plan-drafting
description: >-
  Draft a self-contained plan document for work that will be delegated to
  another coding agent via Snow. Use when preparing to submit a delegation
  task, or when the user asks to write or review a delegation plan.
---

# plan-drafting

A delegated agent never sees this conversation. The plan file is its entire
brief, so it must be self-contained and unambiguous. Write it to a Markdown
file in the workspace with the Write tool, then submit it with the `snow`
skill's delegation flow.

## Gather what the plan needs

Read the workspace (Glob/Grep/Read) until you can state, concretely:

- the current behavior and the requested change;
- files, entry points or interfaces the work touches;
- how the result will be verified (commands, expected outputs, manual steps).

Never invent paths or APIs - verify them in the workspace first.

## Structure of the plan file

1. **Background** - project context, relevant current behavior.
2. **Goal** - the outcome in one or two sentences, stated as a need, not a
   file name.
3. **Constraints** - scope boundaries, style or compatibility requirements,
   things that must not change.
4. **Acceptance criteria** - a numbered list of observable checks; the
   delegated agent uses them to self-test.
5. **References** - exact relative paths of files to read first, if any.

Do NOT put delegation instructions in the plan: target agent, model, workflow
choice and the submission itself are decided outside the plan when submitting
via Snow.

## Review before handing off

- Could an agent with zero context execute it? Every noun either comes from
  the plan or points at a real file.
- Are the acceptance criteria checkable without this conversation?
- Is anything missing that the user said verbally? Ask before writing it in.

Then follow the `snow` skill to submit the file and report the task ID.
