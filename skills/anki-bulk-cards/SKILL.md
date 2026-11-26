---
name: anki-bulk-cards
description: Build, edit, audit, or repair Anki cards at scale through the Agent Connect add-on. Use when a task involves creating many notes, bulk-editing fields or tags, image occlusion, cropping or highlighting slide images, deck integrity checks, find/replace across notes, or verified AnkiWeb sync. Triggers on "make cards from", "bulk add/edit/retag", "fix these cards", "audit my deck", "occlude this figure", "sync and confirm".
---

# Bulk Anki work via Agent Connect

Agent Connect is a fork of AnkiConnect that makes large Anki jobs fast, atomic, and reviewable. It serves **everything on port 8766** — the 70 Agent Connect actions *and* the full upstream AnkiConnect surface (decks, models, GUI, `findNotes`, `storeMediaFile`), since it is a fork of the whole codebase. (On Matt's machine stock AnkiConnect is disabled; if a stock install is active elsewhere it answers on 8765.) Anki must be open. Protocol:

```
POST http://localhost:8766   {"action": "...", "version": 6, "params": {...}}
```

**Start with `plusInfo {"detail": "brief"}`** (~2k tokens: one line per action, recipe names, resolved config). Then, before calling an action, get its params, return shape, and side effects with `plusInfo {"actions": ["name", ...]}` (upstream names work too). Do not guess shapes. Plain `plusInfo` returns everything at once, but it is 20k+ tokens that then ride along in every later turn: avoid it.

**Use the `tools/ac.py` command line instead of hand-written curl** (stdlib, any python3; it ships in the add-on download too, at `tools.dir` from `plusInfo` brief; in Matt's checkout it's `~/Downloads/anki-connect-plus/tools/ac.py`): `ac.py notesSlim query='deck:X' fields='["Text"]' --table notes --keys noteId,fields`. Values parse as JSON, output is compact JSON (or tab-separated rows with `--table`, keys printed once), and a failure is one line: `ERROR [code] message`. `ac.py help` = brief catalog, `ac.py help bulkAddNotes` = that action's docs. `--port` reaches a sandbox Anki.

## The non-negotiable ritual for any write

1. **`syncNow`**, then poll **`syncStatus`** until `job.state == "done"`. AnkiWeb now holds a pre-job copy.
2. **`createBackup`** (`force: true`). Returns `{created: true}` only when a real file landed.
3. **`dryRun: true`** on the write. You get the full validation report — what would change, what would be skipped and why — with zero writes and no undo entry. For field writes add `diff: true` for before/after previews.
4. **Show the user the dry-run result** and get a go. Never skip this on a batch you did not personally verify.
5. Run it for real with an **`undoLabel`** describing the job ("lab 9-12 source slides"). One Ctrl+Z reverts the entire batch; without a label the undo menu is indistinguishable entries.
6. **`syncNow`** again and confirm.

Verified-synced means all three: `job.state == "done"` **and** `required == "no_changes"` **and** `mediaSyncing == false`.

## Token discipline — this is where budgets are won or lost

- **Reading fields:** `notesSlim` with `fields: ["Text"]`, `stripHtml: false`, `maxFieldLength: 0`, `omitEmptyFields: true`. Raw editable HTML, only the field you need, empty fields dropped. Do **not** use stock `notesInfo` for bulk reads — it has no projection and ships every empty field.
- **Reading rendered cards:** `renderCard` with `format: "text"`. On AnKing-style notetypes the default `"html"` is ~95% template JavaScript and CSS. Use `"body"` if you need markup without script/style.
- **Scanning images:** `mediaThumbnails` (one call, downscaled) — never fetch full-size media to look at a batch.
- **Checking media:** `mediaExists`, not `getMediaFilesNames` (which returns the entire media list).
- **Pagination:** `notesSlim` returns `total`, `nextOffset`, and `missing`. Walk `nextOffset` until null.
- **Fewer turns beat smaller calls.** Every round trip re-reads the whole conversation. Batch work into one call (bulk actions, upstream `multi`) or one script that makes many calls and prints a short summary, rather than a chat turn per call.

## Split mechanical from judgment — the biggest cost lever

Anything deterministic belongs in **code**, not in generated tokens. First-letter cloze hints, CSV-to-notes, template formatting, sequence numbering: write a short script, run it, spend nothing per card. Reserve model tokens for the judgment layer — what deserves a card, whether a fact is right, whether the wording is clear.

When drafting, emit **compact card content** (a small object per card) and let code expand it into formatted HTML. Generating full styled HTML per card costs several times more for identical output.

## Matt's card rules (BSOM decks)

Read `~/Documents/anki-backups/BSOM_card_build_spec.md` and `card_style_spec.md` before writing or rewriting cards. Load-bearing rules:

- **Cards land suspended.** New and adjusted cards stay suspended for review; he unsuspends. Suspension state must never change as a side effect — pass `preserveSuspended` on reschedules.
- **Never occlude text in a paragraph.** Text slides become cloze or basic cards; image occlusion is for real anatomical diagrams.
- **Short cards.** ≤3 cloze blanks; split rather than cram. One muscle per card; attachments separate from action+innervation.
- **Leading hints.** Reveal the scaffold, cloze the key term. Hints must be accurate, plain, specific (`motion`, `foramen`, `name`) — never vague (`structure 1`) or jargon.
- **No repeated ideas** across a deck. Fewer, higher-yield cards over exhaustive coverage.
- **Cards mirror their source slide** — lead with the slide's primary term, mirror its structure, move alt-names to Extra.

## Auditing and repair

- **`checkDeckIntegrity`** — one read-only call finds missing media, unbalanced cloze braces, cloze/card ordinal mismatches (the Empty Cards condition), and orphan media. Note `orphanMediaCollectionWide` is collection-wide, unlike the other deck-scoped lists.
- **`bulkReplaceInFields`** — literal or regex find/replace on one field. **Always dry-run first**; it operates on raw HTML, so a careless pattern can rewrite `<img src>` attributes. The preview shows the tag, so the danger is visible before committing.
- **`queryRevlog`** — review history; check `truncated` and walk `nextOffset` rather than trusting the first page.

## Images

- **`addImageOcclusionNote`** — image plus normalized 0–1 rects; no clicking through the editor.
- **`cropImage`** — non-destructive; writes a new file and optionally repoints notes. For an occlusion note use **`cropImageOcclusionImage`** instead, which remaps the masks into the new frame; plain `cropImage` would leave them misaligned.
- Coordinates everywhere are **normalized 0–1 floats**, consistent across occlusion, crop, and highlight actions.

## Hard rules

- **Decks must already exist.** A missing deck comes back as a skipped note, not an auto-created deck — call stock `createDeck` first.
- **Never call `ankihubSuggest*` without explicit per-suggestion approval.** Those submit to real human maintainers under the user's name. One at a time, always after showing the exact diff. For AnKing content changes a `source` is required and gets folded into the rationale in their format.
- **Optional-tag publication is staged, never auto-submitted.** `ankihubStageOptionalTagSuggestion` tags the notes locally (one undo entry), opens the Browser on exactly those notes, and stops — the human right-clicks the selection → AnkiHub → "Suggest Optional Tags" and presses Submit in AnkiHub's own dialog. AnkiHub's ToS forbids scripted posting, so the action touches none of AnkiHub's code or servers; there is deliberately no auto-submit action.
- **`restartAnki` restarts Matt's real Anki — use it only to load add-on changes.** First check he is not mid-review (stock `guiCurrentCard` returns a card while a review is open: then ask him) and that no local-only edits to AnkiHub notes are waiting on a sync, since the reopened profile runs AnkiHub's own startup sync. Then poll `plusInfo` until `instance.pid` changes (`restart and wait` recipe). macOS only.
- **Errors carry codes.** Branch on `errorCode` and honor `retryable`; do not parse English. Per-item skip reasons inside a successful result are plain text by design and are not errors.
- **Report what happened, not what was requested.** Every action distinguishes `updated` from `unchanged`, `changed` from `unsuspended`, `total` from `missing`. Pass those distinctions through to the user verbatim — a batch that "succeeded" while skipping 40 notes is not a success.

## Collection checkup (the doctor)

- **Start with `collectionOverview`, then `collectionDoctor`.** Both are read-only and built small (capped samples, true totals). Findings come worst first; each carries `fix` (an action + params, in dry-run form where the action has one) or a `manualHint`. Fix, then re-run the doctor: `healthy: true` means no errors or warnings left.
- **`checkDatabase` and `checkMedia` change things even when nothing is wrong:** both clear Anki's undo stack. `checkDatabase` backs up first and reports `fullSyncRequired`; `checkMedia` renames badly named files and rewrites those notes. Run their `dryRun` first and tell Matt before the real call.
- **Unused media goes to the trash, not away:** `trashUnusedMedia` (dry-run first) refuses anything still referenced; `restoreTrashedMedia` undoes it. Edit → Undo does not.

## Tuning presets, FSRS, and note types (SPEC 38)

- **Never change a preset, assign decks, apply FSRS params, or change a note type without the user's explicit go.** Show the dry run first.
- Workload questions: `deckPresetReport` → `fsrsSimulate` at a few retentions → poll `fsrsJobStatus` → show average reviews and minutes per day per retention → `updateDeckPreset {set: {desiredRetention}}` only on the user's word.
- `fsrsOptimize` is a job too; it reports before/after log loss and applies only with `apply: true` and only better params.
- `changeNoteType` **forces a full sync** on the next AnkiWeb sync (schema change) and can delete field content and cards: dry run, read the `DATA LOSS` warnings to the user, then pass `acceptFullSync: true`. Never touch AnkiHub-managed note types (`ankihub_id` field) unless the user insists.
