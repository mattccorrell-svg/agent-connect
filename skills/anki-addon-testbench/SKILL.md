---
name: anki-addon-testbench
description: Build, install, run, see and debug Anki add-ons in a throwaway sandbox Anki driven through Agent Connect's test bench actions. Use when writing or fixing an Anki add-on, checking that an .ankiaddon installs cleanly, screenshotting what an add-on draws, reproducing an add-on error, or testing an add-on change without touching the real collection. Triggers on "test my add-on", "does the add-on load", "screenshot the reviewer", "why does this add-on crash", "try the .ankiaddon".
---

# Add-on test bench (Agent Connect, SPEC §36)

The loop: **edit the add-on source → `reload` the sandbox → look (screenshot) → read errors → repeat.** Everything runs in a sandbox Anki with its own base folder, offline and offscreen, so the real profile is never involved.

## Safety rules (non-negotiable)

1. **Sandbox only.** Never launch Anki normally (`open -a Anki`, the app binary). Start Anki only through `tools/anki_sandbox.py`.
2. **Never the real profile.** Never read or write `~/Library/Application Support/Anki2/` (the tool refuses a base or sandbox home inside it, symlinks included). Copy an add-on's source folder out if you need it; `user_files/` and `meta.json` are never copied.
3. **Never port 8766** (the user's real Anki) or 8765. Sandboxes use 8767+; `call` refuses 8765/8766.
4. **Offline by default.** No AnkiWeb sync, no login, no AnkiHub; never copy the AnkiHub add-on (`1322529746`) into a sandbox. `--online` exists only for a human who asks for it.
5. **Stop what you start.** `stop` kills only the PID recorded for that sandbox, after checking its command line. Stop every sandbox before you finish.
6. `devTools` (the gate on `guiWebEval`, `guiMenuAction`, `guiDialogAction`, `addonConfig` with `set`, `addonSetEnabled`) is switched on **only inside sandboxes** by the tool. Never turn it on in the user's real Agent Connect config.

## Commands

```
export AGENT_CONNECT_SANDBOX_HOME=<a scratch folder>     # default ~/.cache/agent-connect/sandboxes
T=tools/anki_sandbox.py
python3 $T create dev --addon ~/src/my_addon --sample      # copies Agent Connect from this repo + your add-on
python3 $T create pkg --package dist/agent_connect.ankiaddon   # clean-install test of a package
python3 $T start dev           # offscreen + offline; waits for the deck list, reports startup blockers
python3 $T call dev guiScreenshot '{"target":"main"}'     # any action, JSON params
python3 $T reload dev          # stop → re-copy sources → start → returns addonErrors
python3 $T stop dev            # polite quit, then SIGTERM/SIGKILL of our own PID only
python3 $T status              # all sandboxes, ports, running PIDs
python3 $T destroy dev         # stop + delete the sandbox folder
python3 $T package --src connect_plus --out /tmp/x.ankiaddon
```

`--sample` seeds 20 notes (12 Basic, 8 Cloze) in deck "Sandbox Sample" on first start.

## Looking and poking

| Need | Action |
|---|---|
| See the screen | `guiScreenshot` → PNG path (`returnBase64` + `maxWidth` on request). `overlays` (default on) paints add-on floating widgets over the main window. `target`: `main`, `active`, or `window` + `title` |
| What is open | `guiWindows` (title, className, geometry, visible, message text) |
| Run JS in a webview | `guiWebEval {js, target}`: `reviewer`, `deckBrowser`, `overview`, `editor`, `bottomBar`, `toolbar`; Promises awaited up to `timeoutMs` |
| Click a menu item | `guiMenuAction {path: "Tools/Check Database"}` |
| Answer a dialog | `guiDialogAction {window, button}` or `{window, close: true}`; `window` matches title, class name (`QMessageBox`), or message text |
| Add-on state | `addonList` (enabled, loaded, failedToLoad, version), `addonConfig`, `addonSetEnabled` (restart = `reload`) |
| Errors | `addonErrors {sinceMs}`: uncaught exceptions with the guilty add-on folder attributed from the traceback; startup "failed to load" shows as `failedToLoad` in `addonList` |
| What an agent changed | `agentLog`: write actions with param keys and counts only, never field text |

## Tips

- Open the reviewer with `guiDeckOverview` then `guiWebEval {"target":"overview","js":"pycmd('study')"}`; on Anki 26.9 `guiDeckReview` can leave the overview on screen.
- Show the answer with `guiShowAnswer`; answer with `guiAnswerCard`.
- After every `reload`, read the returned `addonErrors` before screenshotting.
- An error dialog left open blocks the next step: find it with `guiWindows`, close it with `guiDialogAction`.
- Screenshots go to `user_files/screenshots/` inside the sandbox's Agent Connect copy (newest 50 kept). View the PNG; do not trust a blank image, retake it.
