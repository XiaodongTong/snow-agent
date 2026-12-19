---
name: plan-drafting
description: >-
  Draft or review a self-contained handoff plan when the user requests
  a delegation plan or explicitly asks to delegate work to a coding agent.
---

# plan-drafting

A delegated agent never sees this conversation. Its brief must be
self-contained and unambiguous. A review alone does not require a new file.

## When a plan becomes a file

- In a session that offers `SubmitPlan` (interactive Plan mode) the plan goes
  through that tool, and the user's choice on its card is the only authority.
  Implementing and saving are alternatives: after an implement decision the
  plan text is not saved anywhere, and a plan file is written only after a
  save decision, to the path its tool result names.
- Otherwise, when the user asks for a plan file, write the Markdown in the
  workspace as described below.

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

Drafting or reviewing a plan does not authorize submission. The `snow`
skill covers submission only when the user explicitly requests delegation
or a background handoff.
