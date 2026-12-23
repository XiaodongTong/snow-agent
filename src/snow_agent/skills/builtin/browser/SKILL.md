---
name: browser
description: >-
  Automate and inspect web pages with `snow browser` (Playwright CLI),
  reusing the user's real Chrome session or an isolated browser.
---

# browser

Drive a real or isolated browser through `snow browser` using `Bash`, and
inspect saved snapshot and screenshot artifacts with `Read`, `Grep`, and
`Glob`. This skill provides workflow instructions only; it grants no extra
tools or permissions.

## Commands

- `snow browser status` — check Node, managed `@playwright/cli`, Chrome/Edge,
  and attachable real Chrome instances.
- `snow browser setup` — bootstrap managed `@playwright/cli` (and portable
  Node if needed).
- `snow browser connect [--mode auto|cdp|extension]` — guide and wait to
  attach the user's real Chrome with full login state reuse
  (`chrome://inspect/#remote-debugging`).
- `snow browser run [--session NAME] [--attach auto|cdp|extension|none] [--isolated] -- <playwright-cli args...>`
  — execute browser actions. Auto-bootstraps on first run, stores
  `.playwright-cli/` artifacts under `<config_dir>/browser/sessions/<session>/`
  so the git workspace stays clean, and attaches real Chrome when available
  (falling back to an isolated session).
  - Common actions: `open <url>`, `snapshot`, `click <ref>`,
    `fill <ref> <value>`, `type <text>`, `press <key>`, `screenshot`,
    `console`, `network`, `tab-list`, `tab-new`, `tab-select <n>`,
    `tab-close`, `eval <expr>`.
- `snow browser clean [--session NAME] [--all]` — remove temporary session
  artifacts without closing the user's real Chrome.

## Workflow

1. **Check or start directly**: Run `snow browser status` to inspect
   readiness and attachable browsers, or invoke `snow browser run ...`
   directly (it auto-bootstraps on first run). If the task requires the
   user's real logged-in Chrome and none is attached yet, run
   `snow browser connect` and guide the user to enable remote debugging at
   `chrome://inspect/#remote-debugging`. Use `--attach cdp` or
   `--attach extension` to require real Chrome, or `--isolated` /
   `--attach none` for a clean isolated browser.
2. **Prefer snapshots and element refs**: Run `snapshot` to inspect the DOM
   and obtain element `ref` handles for `click <ref>`, `fill <ref> <value>`,
   `type <text>`, and `press <key>`. Inspect saved snapshot `.yml` files
   under `<config_dir>/browser/sessions/<session>/` with `Read` or `Grep`
   rather than dumping entire large snapshots into `Bash` stdout.
3. **Verify visuals with screenshots**: Capture `screenshot` when checking
   layout, styling, or visual state, then inspect the saved `.png` artifact
   path with `Read` (which supports PNG visual reading).
4. **Check console and network when debugging**: When troubleshooting web
   apps, inspect `console` and `network` errors alongside DOM snapshots to
   catch runtime exceptions and failed requests.
5. **Keep context and artifacts tidy**: Use `snow browser clean` to remove
   temporary session artifacts when finished. For multi-step browser
   exploration or UI verification, delegating to the `browser` subagent role
   isolates snapshot noise from the main coding context.

## Safety and login-state rules

- **Never close the user's real Chrome**: When attached to the user's real
  Chrome, never close the browser window (do not run `close` or `close-all`);
  only `tab-close` tabs created for the task.
- **Confirm irreversible or sensitive actions**: Before submitting forms,
  deleting data, posting or sending messages, making payments, or changing
  account/security settings on logged-in sites, stop and confirm with the
  user.
- **Never bypass CAPTCHAs or anti-bot gates**: Pause and ask the user to
  complete any CAPTCHA or verification challenge in the real browser window.
