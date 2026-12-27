---
name: browser
description: >-
  Operate the user's everyday Chrome or Edge directly with `snow browser`.
  Reuse login state, handle setup and connection yourself, and use isolation
  only on explicit user request.
---

# browser

Run `snow browser` yourself using `Bash`, and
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
  so the git workspace stays clean. Auto requires a real browser.
  - Common actions: `open <url>`, `snapshot`, `click <ref>`,
    `fill <ref> <value>`, `type <text>`, `press <key>`, `screenshot`,
    `console`, `network`, `tab-list`, `tab-new`, `tab-select <n>`,
    `tab-close`, `eval <expr>`.
- `snow browser clean [--session NAME] [--all]` — remove temporary session
  artifacts without closing the user's real Chrome.

## Workflow

1. **Act directly and reuse login state**. For readiness questions check
   `snow browser status` yourself. For actions keep the same session throughout.
   Use `snow browser run -- open <url>` for a new tab, or `tab-list` and
   `tab-select` for an existing tab. Use `goto` only to navigate that tab.
   Never suggest or select `--isolated` or `--attach none` unless the user
   explicitly requests a separate browser or a clean login state.
   - If authorization is needed or `browser_not_attachable` occurs, tell the
     user what to click before waiting. Run `snow browser connect` yourself
     with the same session and a Bash timeout of 90 seconds. It attempts to
     open the settings page when needed. Ask the user to enable remote
     debugging there (Chrome: `chrome://inspect/#remote-debugging`, Edge:
     `edge://inspect/#remote-debugging`) or approve the connection prompt.
     Never ask the user to run shell commands. If waiting times out, check
     readiness again and report the specific remaining browser step.
   - On connection, retry the pending action automatically. Verify the target
     tab and site login before claiming success. If sign-in is needed, let
     the user sign in there and continue in that tab.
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
