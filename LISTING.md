# AnkiWeb listing copy — Agent Connect

**Title:** Agent Connect

**Support page / homepage:** https://github.com/mattccorrell-svg/agent-connect

---

## Description (paste into AnkiWeb)

**A fork of [AnkiConnect](https://foosoft.net/projects/anki-connect/) by Alex Yatskov (FooSoft Productions), GPLv3. Not affiliated with or endorsed by the original author.**

Agent Connect keeps everything AnkiConnect does and adds 70 actions built for driving Anki from a script or an AI agent — where the work is done in bulk, and where a mistake is expensive.

**What it adds**

- **Bulk writes that are one transaction and one undo.** 500 notes in ~0.06s. Ctrl+Z reverts the whole batch. Name the batch with `undoLabel` so your Undo menu is readable.
- **Dry runs.** Every bulk action takes `dryRun: true`: full validation, a complete report of what *would* change, and zero writes.
- **Answers that describe what happened.** Actions distinguish `updated` from `unchanged`, `changed` from `unsuspended`, `total` from `missing`. A batch that "succeeded" while skipping 40 notes says so.
- **Image occlusion from the API** — create, read, and update IO notes; crop an image and have its masks remapped with it.
- **Deck maintenance** — `checkDeckIntegrity` (missing media, unbalanced cloze, empty cards, orphan media), `renameDeck` (whole subtree, options presets preserved), segment-aware `renameTag` (renaming `lab1` never touches `lab10`), regex find/replace with a preview.
- **Filtered decks** — create, rebuild, report, empty.
- **Verified sync** — `syncNow` runs in the background; `syncStatus` tells you whether the collection *actually* matches AnkiWeb.
- **Exports that refuse to be silently wrong** — a deck export stops if cards are sitting in a filtered deck, instead of quietly omitting them.
- **A mechanic for your collection** — `collectionOverview` and `collectionDoctor` give a one-call checkup (duplicates, broken clozes, missing or unused media, leeches, risky deck settings, overdue backlog), each problem with the action that fixes it. Plus Anki's own Check Database (backup first) and Check Media, a media trash you can restore from, and a review forecast.
- **Tuning** — deck presets with previews and undo (subdecks keep their own limits), Anki's own FSRS optimizer and workload simulator ("what if retention were 0.85?"), and Change Note Type that refuses to force a full sync or touch AnkiHub notes unless you say so.
- **An add-on test bench** — screenshots of Anki's windows, add-on error tracebacks, add-on config, and an audit log of every change an agent made. `tools/anki_sandbox.py` runs a throwaway, offline Anki for testing add-ons without touching your own profile.
- **Built to keep AI costs down** — `plusInfo {"detail": "brief"}` describes all 70 actions in ~2.5k tokens instead of ~28k, and `tools/ac.py` gives compact command-line output.
- **Self-documenting** — call `plusInfo` for every action's parameters, return shape, error codes, and usage recipes. Machine-readable error codes with a `retryable` flag.

**Getting started**

Runs on `http://localhost:8766` (stock AnkiConnect uses 8765, so both can run side by side). Same request format as AnkiConnect:

    POST http://localhost:8766
    {"action": "plusInfo", "version": 6, "params": {"detail": "brief"}}

Start with the brief catalog, then ask for the actions you need: `{"actions": ["bulkAddNotes"]}`.

**Security**

It listens on localhost only and ships with no password, exactly like AnkiConnect. Anything that can reach the port can modify your collection. **Do not expose it to the internet or a shared network.** Set `apiKey` in the add-on config if other software on your machine shouldn't have access.

The add-on test bench's `devTools` switch (off by default) goes further: with it on, anything that can reach the port can click through Anki's menus and dialogs and run JavaScript in its pages. Leave it off on the profile you study with, and set `apiKey` whenever it is on.

**Requirements and caveats**

- Requires **Anki 25.09 or newer** (tested on 26.9.4).
- Developed and tested on **macOS**. It should be portable, but Windows and Linux are untested — reports welcome on GitHub.
- The three `ankihub*` actions are **experimental**: they depend on the third-party AnkiHub add-on and may break when it updates. Everything else works without AnkiHub installed.
- One deliberate difference from stock Anki: rescheduling a suspended card normally un-suspends it. This add-on puts the suspension back and tells you it did. Switch it off with `preserveSuspendedOnReschedule: false` in the config.

**Source and license**

GPLv3, same as the original. Full source, specification, and 33 test suites: https://github.com/mattccorrell-svg/agent-connect
