# Copyright 2016-2021 Alex Yatskov
# Copyright (C) 2026 Matthew Correll (Agent Connect modifications)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

"""Business logic for the Agent Connect actions.

Part of Agent Connect, a fork of AnkiConnect by Alex Yatskov (FooSoft
Productions) — https://git.sr.ht/~foosoft/anki-connect

Every public function is a pure function over anki.collection.Collection;
this module never imports aqt so it stays headless-testable.
"""

import base64
import binascii
import datetime
import html
import json
import os
import re
import unicodedata
import urllib.parse

import anki.collection
import anki.consts
import anki.notes
import anki.notes_pb2
import anki.sync
import anki.utils
from anki.decks import FilteredDeckConfig
from anki.errors import (FilteredDeckError, Interrupted, InvalidInput,
                         NetworkError, NotFoundError, SearchError, SyncError,
                         SyncErrorKind)

PLUS_VERSION = "1.8.1"
# The SPEC revision this code implements, kept in lockstep with SPEC.md's
# "Version: <PLUS_VERSION> (spec revision <PLUS_SPEC_REVISION>" header (test-
# locked). Revision 15 is the first revision that changed what two actions DO
# to the collection by default rather than only what they return, so plusInfo
# needs ONE machine-readable field that a caching client can branch on:
# PLUS_VERSION moves on behavior changes, specRevision names the contract.
# Revision 18 (round-5 field feedback) is docs + additive keys + dry-run
# fields with NO behavior change, so PLUS_VERSION moved only its PATCH
# (1.3.0 -> 1.3.1). Revision 19 adds two actions (SPEC 32,
# createFilteredDeck/rebuildFilteredDeck) while changing NO existing
# action's defaults: new capability moves the MINOR (1.3.1 -> 1.4.0, plain
# semver), and the guarantee the caching client relies on still holds in
# the direction that matters — a default-behavior change always moves the
# minor, so an unmoved minor still proves no default changed underneath it.
# Revision 20 adds ONE action (SPEC 33, ankihubStageOptionalTagSuggestion —
# staged, HUMAN-submitted optional-tag suggestions: validate locally, tag as
# one undoable batch, open the Browser on exactly those notes, then STOP;
# the human right-clicks -> AnkiHub -> Suggest Optional Tags and presses
# Submit. Deliberately no auto-submit variant and ZERO AnkiHub code/network
# touched by this action, per AnkiHub's ToS automated-use clause and the
# project's written-permission constraint) and again changes NO existing
# action's defaults: same rule, minor moves (1.4.0 -> 1.5.0).
# Revision 21 adds FOUR actions (SPEC 34, First Aid pages from the user's
# own PDF: firstAidStatus/firstAidPick/firstAidFind/firstAidPage, ported from
# UBridge) and changes NO existing action's defaults: same rule, minor moves
# (1.5.0 -> 1.6.0).
# Revision 22 (SPEC 3.1 amended) runs read-only requests on Anki's collection
# worker thread so a long search stops freezing the Anki window. No action's
# params, defaults, keys or results change, so only the PATCH moves
# (1.6.0 -> 1.6.1).
# Revision 23 adds ONE action (SPEC 35, restartAnki — quit and reopen Anki so
# add-on changes load without a human; macOS only) and adds plusInfo's
# 'instance' key so a caller can tell the reopened Anki from the old one. No
# existing action's defaults change: minor moves (1.6.1 -> 1.7.0).
# Revision 24 (SPEC 36-39, 2026-11-15): the add-on test bench, the
# collection doctor, tuning/restructuring, and plusInfo's token-saving
# modes -- 28 new actions, additive; checkDatabase-style full-sync opt-ins
# and the unused-media safety net tighten new actions only: minor moves
# (1.7.0 -> 1.8.0).
PLUS_SPEC_REVISION = 25
PLUS_ACTIONS = ["bulkAddNotes", "bulkUpdateNoteFields", "bulkAddTags",
                "addImageOcclusionNote", "getImageOcclusionNote",
                "updateImageOcclusionNote", "queryRevlog", "createBackup",
                # crop a media image into a NEW media file (original kept), optionally rewriting notes to reference it
                "cropImage",
                # crop an IO note's base image and remap its occlusion rects into the cropped frame, one undo entry
                "cropImageOcclusionImage",
                # render cards' question/answer HTML + css through Anki's own template pipeline (read-only)
                "renderCard",
                # compact, paginated, HTML-stripped note reader built for LLM consumption (read-only)
                "notesSlim",
                # base64 thumbnails of media images: aspect-preserved, never upscaled (read-only)
                "mediaThumbnails",
                # do these bare media filenames exist? membership probe without the full listing (read-only)
                "mediaExists",
                # store many media files (base64 data or absolute path) in one call; per-item {requested, actual}
                "storeMediaFilesBulk",
                # suspend or unsuspend cards as one undoable batch
                "bulkSuspend",
                # reschedule cards' due dates ('0', '1-7', '3!') as one undoable batch
                "bulkSetDueDate",
                # export a deck (and its subdecks) to a .apkg file, never overwriting
                "exportDeckApkg",
                # read-only sync probe: login, local dirtiness, server-required kind, async job state
                "syncStatus",
                # start a normal AnkiWeb sync as a background job (never full-sync, never dialogs); poll syncStatus
                "syncNow",
                # AnkiHub bridge: install/enable/login/deck status + add-on compatibility probe (read-only, never network)
                "ankihubStatus",
                # submit ONE change suggestion for an existing AnkiHub note through the installed AnkiHub add-on
                "ankihubSuggestNoteUpdate",
                # submit ONE new-note suggestion; duplicate conflicts can auto-resubmit as a change suggestion
                "ankihubSuggestNewNote",
                # stage an optional-tag suggestion: tag locally (one undoable batch), open the Browser on exactly those notes, STOP — a HUMAN right-clicks -> AnkiHub -> Suggest Optional Tags and submits (zero AnkiHub calls here)
                "ankihubStageOptionalTagSuggestion",
                # READ-ONLY deck audit: missing media, malformed clozes, cloze/card drift, optional orphan-media scan
                "checkDeckIntegrity",
                # find/replace (literal or regex) on ONE named field's raw HTML, one undoable batch, dryRun preview
                "bulkReplaceInFields",
                # read Anki's own undo stack: what a single undo/redo would do right now (read-only)
                "undoStatus",
                # rename a deck IN PLACE, whole subtree at once: options presets, description, collapse state survive
                "renameDeck",
                # set or clear (flag 0) the colored flag on many cards as one undoable batch
                "bulkSetFlag",
                # segment-aware tag rename/move via anki's own op: lab1 -> lab01 never touches lab10
                "renameTag",
                # which filtered decks hold whose cards right now — the pre-export safety probe (read-only)
                "filteredDeckReport",
                # send every card in ONE filtered deck back to its home deck, one undoable op
                "emptyFilteredDeck",
                # create + build a filtered (cram) deck from a search: GUI-faithful defaults, dry-run sizing, one undoable op
                "createFilteredDeck",
                # empty-then-regather ONE filtered deck by its saved terms; reports both halves honestly
                "rebuildFilteredDeck",
                # anki's Empty Cards report as data: per-note empty cards + what deletion would keep (read-only)
                "getEmptyCards",
                # delete empty cards the way anki's own dialog does: never a note's last card, one undoable batch
                "deleteEmptyCards",
                # First Aid pages from the user's OWN PDF (SPEC 34): is it chosen + indexed? (starts indexing; never the network)
                "firstAidStatus",
                # Anki's own file dialog: the HUMAN chooses the PDF (the path never travels in a request)
                "firstAidPick",
                # AnKing #FirstAid tags -> pages of that PDF, UBridge's in-order matcher (read-only)
                "firstAidFind",
                # one page of that PDF as a PNG, the tag's headings highlighted (read-only, drawn in memory)
                "firstAidPage",
                # quit Anki and reopen it (macOS) so add-on changes load without a human; poll plusInfo's instance.pid
                "restartAnki",
                # --- test bench (rev 24) ---
                # PNG of the main window, the active dialog, or a window by title (QWidget.grab, works offscreen)
                "guiScreenshot",
                # visible top-level windows/dialogs: title, class, modal, active, geometry (read-only)
                "guiWindows",
                # [devTools] run JS in the reviewer/deck browser/overview/editor/bottom bar/toolbar webview, get the JSON value
                "guiWebEval",
                # [devTools] trigger a main-window menu item by its visible path, e.g. "Tools/Check Database"
                "guiMenuAction",
                # [devTools] press a button in, or close, an open dialog (dismiss what a test opened)
                "guiDialogAction",
                # every add-on folder: name, AnkiWeb id, enabled, loaded, modified, config, version (read-only)
                "addonList",
                # uncaught exceptions since Agent Connect loaded, attributed to add-on folders, + failed imports
                "addonErrors",
                # read an add-on's config; [devTools] merge-set keys it ships, with a diff and dryRun
                "addonConfig",
                # [devTools] enable/disable an add-on (never Agent Connect itself); takes effect on restart
                "addonSetEnabled",
                # the audit trail: one line per successful write (action, param KEYS, counts, undo entry)
                "agentLog",
                # --- doctor (rev 24) --- SPEC 37, logic in mechanic.py
                # one-call "under the hood" summary: versions, sizes, deck tree counts, note types, presets (read-only)
                "collectionOverview",
                # read-only health report: findings with severity, capped sample ids and the action that fixes each
                "collectionDoctor",
                # Anki's Browse > Find Duplicates as data; optional 'duplicate' tagging as one undoable batch
                "findDuplicateNotes",
                # leech cards with lapses, ease/difficulty, last review and short stripped fields (read-only)
                "leechReport",
                # Anki's Tools > Check Database, after a backup; reports problems and full-sync truth
                "checkDatabase",
                # Anki's Tools > Check Media (it renames bad file names and clears undo); dryRun = read-only scan
                "checkMedia",
                # move unused media to Anki's media trash (recoverable); refuses anything still referenced
                "trashUnusedMedia",
                # Check Media > Restore Deleted: bring trashed media back
                "restoreTrashedMedia",
                # review + learning due per day for the next N days, plus overdue now (read-only)
                "workloadForecast",
                # --- tuning (rev 24) ---
                # every options preset: key settings, FSRS on/params, decks using it (read-only)
                "deckPresetReport",
                # validated preset edit with old->new diff and dryRun; one undoable deck-options Save
                "updateDeckPreset",
                # point decks (optionally + subdecks) at a preset; filtered decks refused; one undo entry
                "assignDeckPreset",
                # new preset (defaults or cloned) with dryRun, undo, name-collision refusal
                "createDeckPreset",
                # Anki's own FSRS optimizer as a background job; applies only better params (apply=true)
                "fsrsOptimize",
                # Anki's own FSRS workload simulator per desired retention, as a background job (settings untouched)
                "fsrsSimulate",
                # poll an fsrsOptimize/fsrsSimulate job (reads only the add-on's job state)
                "fsrsJobStatus",
                # note types: counts, fields, templates, sort field, clones, unused, AnkiHub-managed (read-only)
                "noteTypeReport",
                # Browse > Change Note Type: explicit maps, data-loss dry run, full-sync + AnkiHub guards
                "changeNoteType",
                "plusInfo"]
# One-line summaries served by plusInfo's actionDocs (SPEC 4.9): the
# discoverability surface for LLM callers. Keep every PLUS_ACTIONS name
# present here; param signatures are read live off the plus.py wrappers.
PLUS_ACTION_SUMMARIES = {
    "bulkAddNotes": "Add many notes as one undoable batch (duplicate precheck, atomic revert, dryRun preview). Optional suspended-draft mode (SPEC 27): pass suspend=true (or set config key 'suspendNewCards', ships false) and the cards this batch creates are left SUSPENDED inside the same undo entry and listed in 'suspended' — a generated draft never enters review before a human unsuspends it. plusInfo's effectiveConfig reports this install's RESOLVED value of 'suspendNewCards'.",
    "bulkUpdateNoteFields": "Update fields and/or replace tags on many notes as one undoable batch; byte-identical no-ops are not written and are reported in 'unchanged'. dryRun=true with diff=true adds a per-field before/after preview capped at maxPreview.",
    "bulkAddTags": "Add tags to many notes as one undoable batch; only notes actually changed are written and reported in 'updated'.",
    "addImageOcclusionNote": "Create a native Image Occlusion note from an image path or base64 data plus normalized 0-1 rects.",
    "getImageOcclusionNote": "Read an IO note's image filename, occlusion shapes, header, backExtra, tags (read-only).",
    "updateImageOcclusionNote": "Update an IO note's occlusions/header/backExtra/tags; omitted params are kept (the image cannot be changed).",
    "queryRevlog": "Read-only review-history query with cardIds/noteIds/deckName/sinceMs/untilMs filters; paginated via offset+limit with total/truncated/nextOffset.",
    "createBackup": "Create a .colpkg backup in the profile's backups folder; created=false means nothing changed since the last backup.",
    "cropImage": "Crop a media image into a NEW media file (original kept), optionally rewriting notes to reference it.",
    "cropImageOcclusionImage": "Crop an IO note's base image and remap its occlusion rects into the cropped frame, one undo entry.",
    "renderCard": "Render cards' question/answer through Anki's template pipeline (read-only); format='html' (verbatim, scripts/styles included), 'body' (script/style blocks removed), or 'text' (visible text only). cssMode controls notetype CSS: 'perCard' (default for html/body), 'byNotetype' (one top-level cssByNotetype map, no per-card css) or 'omit' (default for format='text', where css is meaningless); every card carries 'notetype'.",
    "notesSlim": "Compact paginated note reader for LLM consumption; exactly one of query/noteIds is required. stripHtml (default true; false returns raw field HTML), fields projection, omitEmptyFields, maxFieldLength with per-note truncatedFields. Under noteIds, 'total' counts the ids actually FOUND and 'missing' lists the ids that no longer exist. Raw-fidelity field projection: fields=[...] + stripHtml=false + maxFieldLength=0 returns the chosen fields' exact stored HTML, untruncated.",
    "mediaThumbnails": "Base64 thumbnails of media images: aspect-preserved, never upscaled (read-only).",
    "mediaExists": "Membership probe: which of these bare media filenames exist in the media folder (read-only, input order; malformed/path-y names report exists:false). actualName reveals the true stored spelling when the filesystem matched case-insensitively (macOS/Windows) — a name that only differs in case will 404 on AnkiWeb/Linux/iOS.",
    "storeMediaFilesBulk": "Store many media files (base64 data or absolute path) in one call; per-item {requested, actual} makes Anki's dedup/rename decision visible, {requested, error} on failures, input order.",
    "bulkSuspend": "Suspend or unsuspend cards as one undoable batch; changedIds lists the cards actually written.",
    "bulkSetDueDate": "Reschedule cards' due dates ('0', '1-7', '3!') as one undoable batch. WARNING: Anki's set_due_date RESURRECTS suspended and buried cards — every targeted card becomes a normal review card; the ids it revived are reported in 'unsuspended'/'unburied'. DELIBERATE DEVIATION FROM ANKI (SPEC 27): 'preserveSuspended' defaults to config key 'preserveSuspendedOnReschedule' (SHIPS true; plusInfo's effectiveConfig reports this install's resolved value), so the cards it revived are RE-SUSPENDED inside the same undo entry and listed in 'resuspended' (buried cards are deliberately NOT re-buried). Pass preserveSuspended=false (or flip the config key) for stock behavior. It also always writes (no no-op suppression: '1-7' is nondeterministic by design); dryRun=true predicts changedIds and the whole resurrection/re-suspension set without writing anything.",
    "exportDeckApkg": "Export a deck (and its subdecks) to a .apkg file, never overwriting. FAIL-CLOSED since revision 17 (SPEC 29.3): if any card whose HOME deck is inside the export scope currently sits in a filtered deck, OR any filtered deck nested inside the scope holds cards homed OUTSIDE it, the call refuses with [cards_in_filtered_decks] — a deck-scoped .apkg silently OMITS every note whose cards are all in out-of-scope filtered decks, ships the rest of the displaced cards scheduling-reset, and ships nested filters' FOREIGN notes into the filter recreated as a regular deck (a real class deck nearly shipped missing 141 cards / 96 notes this way). Run emptyFilteredDeck on the named decks first, or pass allowFilteredOmission=true to export anyway with the damage itemized in 'warnings' (always present, [] on a clean export).",
    "syncStatus": "Read-only sync probe: login, local dirtiness, server-required kind, async job state.",
    "syncNow": "Start a normal AnkiWeb sync as a background job (never full-sync, never dialogs); poll syncStatus.",
    "ankihubStatus": "AnkiHub bridge probe: install/enable/login/deck status + add-on compatibility (read-only, never network).",
    "ankihubSuggestNoteUpdate": "Submit ONE change suggestion for an existing AnkiHub note through the installed AnkiHub add-on.",
    "ankihubSuggestNewNote": "Submit ONE new-note suggestion; duplicate conflicts can auto-resubmit as a change suggestion.",
    "ankihubStageOptionalTagSuggestion": "STAGE an AnkiHub optional-tag suggestion for a HUMAN to submit: after all-or-nothing local validation (tag must be 'AnkiHub_Optional::<TagGroup>::<Tag>', every note must exist, all notes on ONE AnkiHub deck, at most 500 notes/call), the tag is applied locally as ONE undoable batch, then the Browser opens on exactly those notes and the action STOPS — the human right-clicks the selection -> AnkiHub -> 'Suggest Optional Tags', reviews, and presses Submit in AnkiHub's own dialog. This action NEVER submits and makes ZERO AnkiHub calls — it touches none of the add-on's network code, not even to open their dialog (their ToS prohibits scripted posting; see the 'staged optional-tag publication' recipe); the only add-on reads are local (login flag, deck mapping). GUI-COUPLED: the real run needs the Anki window for the Browser; dryRun validates everything and predicts the tag write with nothing written and nothing opened. Requires the AnkiHub add-on installed, enabled, compatible and logged in.",
    "checkDeckIntegrity": "Read-only integrity audit of a deck and its subdecks: missing media per field, unbalanced cloze markers, cloze-vs-card ordinal drift, cloze notes with zero effective clozes, optional orphan-media scan. Every list is deck-scoped EXCEPT orphanMediaCollectionWide, which is COLLECTION-WIDE (capped by orphanMediaLimit, full size in orphanMediaCount).",
    "bulkReplaceInFields": "Find/replace (literal or python-regex) on ONE named field's raw HTML, as one undoable batch; field, find and replace are required, plus exactly one of query/noteIds. dryRun returns a capped before/after preview.",
    "undoStatus": "Read Anki's undo stack (read-only): what a single undo/redo would do right now, plus lastStep — the observed truth behind every action's undoEntry.",
    "renameDeck": "Rename a deck IN PLACE — every subdeck follows in the same call, and the options-preset assignments, per-deck descriptions and collapse state all survive (the create/changeDeck/deleteDecks workaround silently resets subdeck presets to Default, changing scheduling with no error). One backend op, one undo entry. A newName (or implied descendant name) already taken by ANY deck other than the very deck being renamed onto it — the renamed deck's own descendants included — is refused with [duplicate] instead of inheriting anki's silent auto-rename; a case-only respelling stays legal. newName must arrive normalized: an empty or whitespace-padded '::' component is refused with [invalid_param] (the backend would silently rewrite it, making the dry-run prediction a lie). dryRun previews every resulting {from, to} pair, descendants included.",
    "bulkSetFlag": "Set or clear (flag: 0-7, 0 = no flag) the colored flag on many cards as one undoable batch. 'updated'/'unchanged' are split from the cards' REAL pre-op flags, so re-flagging is a reported no-op (nothing written, no undo entry). The sanctioned route for the flag-inbox workflow — a human flags cards in review, an agent fixes them and finally CLEARS the flag (stock's only route is setSpecificValueOfCard, which clobbers the whole flags byte and creates no undo entry). dryRun previews the split.",
    "renameTag": "Rename/move a tag AND its '::' subtree with anki's own segment-aware op: renaming lab1 to lab01 rewrites lab1 and lab1::* but never touches lab10 (stock replaceTagsInAllNotes matches whole tags only, so it strands the children — and it writes per note with no undo entry). Matching is case-insensitive; renaming onto an existing tag MERGES the trees, disclosed in 'merged'. dryRun lists the exact {from, to} pairs so the prefix-collision safety is visible before anything is written.",
    "filteredDeckReport": "Read-only census of filtered decks: per filtered deck, how many cards it currently holds and which HOME decks those cards belong to ({name: count}). Pass deckName (a regular deck) to scope to cards homed in that subtree — the pre-export probe: totalCards is then the home-side count exportDeckApkg's fail-closed check trips on (the check ALSO flags filtered decks nested inside the export scope that hold foreign-homed cards; those show as rows of an UNSCOPED report), and the rows name the decks to pass to emptyFilteredDeck. A deckName naming a filtered deck reports just that deck. The census half of the filtered-deck lifecycle: pairs with createFilteredDeck/rebuildFilteredDeck (the build half) and emptyFilteredDeck (the remediation).",
    "emptyFilteredDeck": "Send every card in ONE filtered deck back to its home deck (the API equivalent of the deck's own Empty action, col.sched.empty_filtered_deck) as one undoable op — the remediation step exportDeckApkg's [cards_in_filtered_decks] refusal points at; stock AnkiConnect has no way to do this. Exactly one of deckName/deckId. Reports the homeDecks breakdown of what went home; emptying an already-empty filtered deck is a reported no-op (nothing written). dryRun previews the same numbers. createFilteredDeck/rebuildFilteredDeck are the build half of the same filtered-deck lifecycle.",
    "createFilteredDeck": "Create AND build a filtered (cram) deck from a search as one undoable op — the API equivalent of Tools > Create Filtered Deck (col.sched.add_or_update_filtered_deck): 'cram everything tagged PI9 that is due' is {name: 'PI9 cram', searchQuery: 'tag:PI9 is:due'}. Defaults mirror anki's own new-filtered-deck template: limit 100, order 'random', reschedule true; the optional secondFilter ships limit 20, order 'due'. Suspended cards, buried cards, and cards already in another filtered deck are NEVER gathered (anki's own gather rule, probe-verified). Refuses instead of surprising: a taken name is [duplicate] (anki would silently rename to 'name+'), zero gatherable cards is [validation_error] with nothing created (the GUI's own refusal), and a filtered parent deck is [validation_error] (anki forbids children there). dryRun answers 'how big would this deck be' WITHOUT creating anything: wouldGather plus an 'exact' flag with wouldGatherMin/Max bounds (equal when exact; a secondFilter overlapping the first term under a binding first limit makes the split gather-order-dependent — RANDOM is nondeterministic — so no point prediction exists and wouldGather reports the upper bound).",
    "rebuildFilteredDeck": "Empty-then-regather ONE existing filtered deck by its SAVED search terms (col.sched.rebuild_filtered_deck — the deck's own Rebuild button): cards go home, then the saved searches gather from scratch, one undoable op. Reports both halves honestly: returnedFirst (pre-op residency, observed before the op) and cardsGathered (post-op residency). Rebuilding to zero is legal and leaves the deck empty (anki's behavior); rebuilding an EMPTY deck whose saved terms would also gather nothing is a reported no-op (nothing written, no undo entry). Exactly one of deckName/deckId; a regular deck is [validation_error]. dryRun predicts wouldReturn + wouldGather with the same exact/bounds semantics as createFilteredDeck — except the deck's OWN cards count as re-gatherable — and termsIgnored counts saved terms beyond the two anki actually gathers.",
    "getEmptyCards": "Anki's Tools > Empty Cards report as data (read-only): per note, the empty cards' ids and ordinals, exactly which of them deleteEmptyCards would delete, and the one card it would PROTECT when every card of the note is empty (deletion never removes a note's last card — anki's own dialog rule). Optional deckName scopes to notes with at least one empty card homed in that subtree. checkDeckIntegrity's clozeCardMismatch DETECTS the drift; this is the actionable report.",
    "deleteEmptyCards": "Delete empty cards as one undoable batch, honoring the same protection as anki's own Empty Cards dialog with 'keep notes' on: an all-empty note keeps its first card (reported in 'protected') and the note itself is NEVER deleted — notesPreserved post-checks that. noteIds=null acts on everything the live report finds; requested ids without empty cards land in skipped with a reason. dryRun previews the exact card ids.",
    "firstAidStatus": "Is the user's OWN First Aid PDF chosen and indexed? {file (its name only, never its folder), pageCount, ready, progress 0..1, problem}. problem is null, 'missing' (the chosen file is not there any more), 'scan' (no text to search, or not readable as a PDF at all), 'password' (password-protected) or 'unavailable' (this Anki's Qt has no PDF reader, PyQt6.QtPdf). When a PDF is chosen and not indexed yet, this starts indexing it on a background thread (once per file: the page-text index is kept in the add-on's user_files) — poll until ready. The PDF is only read, on this computer: never copied, changed, uploaded or sent; nothing here touches the network or the collection.",
    "firstAidPick": "Open Anki's own file dialog so the HUMAN chooses their First Aid PDF; saves its path in config key 'first_aid_pdf', starts indexing it, and answers with firstAidStatus's shape — or {cancelled: true}. The path never travels in a request: only this dialog sets it. Blocks until the dialog closes (other requests are still answered meanwhile); a second firstAidPick while the dialog is open is [validation_error]; before Anki's main window is up it is [collection_unavailable] (retryable). When this Anki can't read PDFs it opens nothing and returns the status (problem 'unavailable').",
    "firstAidFind": "Map AnKing First Aid tags ('#AK_Step1_v12::#FirstAid::14_Renal::04_Pathology::21_Nephroblastoma', with or without a trailing '::Extra'; at most 100 per call) to pages of the user's own First Aid PDF, by text search (UBridge's matcher: a numbered topic is placed IN ORDER with its section's other topics, read once from the collection's own #FirstAid tags, so a name on an earlier flowchart page doesn't win). pages[tag] is {page (0-based), label (the number printed on that page)} or null (not a First Aid topic tag, or no page has it). While the index isn't ready, pages is {} — poll firstAidStatus; like it, this starts indexing a chosen PDF that isn't indexed yet. near is how many pages a viewer may turn to either side of a topic's own. Never touches the network; reads the collection's tag list only.",
    "firstAidPage": "Draw ONE page of the user's First Aid PDF as a PNG, 1400 px wide (UBridge's renderer), with the tag's headings lightly highlighted when 'tag' (a First Aid tag, as for firstAidFind) is given. A page outside the PDF is [invalid_param]; no PDF chosen, or the file gone, is [not_found]; a PDF this Anki can't draw is [unsupported_format]. Read-only: drawn in memory and returned, never written to disk, and it starts no indexing.",
    "restartAnki": "Quit Anki and open it again (macOS only), so add-on changes load without a human restarting it. Answers first, then Anki closes about half a second later through its normal quit path (the collection is saved as on any quit) and a small helper process reopens the same Anki app once the old one has exited. syncOnClose=false (default) skips only the close-time AnkiWeb sync; the reopened profile still runs Anki's own sync-on-open when auto sync is on (reported as reopenSyncs), and every add-on's startup work runs again (AnkiHub's sync on startup included, if you turned it on). To wait for it: poll plusInfo until instance.pid differs from the pid this returned (connection refused in between is normal). An Add window with unsaved input makes Anki ask the human before closing; if they cancel, Anki stays open and nothing reopens. A second call while one is pending returns {scheduled: false, reason: 'already_scheduled'}. dryRun=true reports what would happen and does nothing.",
    # --- test bench (rev 24) ---
    "guiScreenshot": "PNG screenshot of Anki: target 'main' (default), 'active' (the frontmost dialog) or 'window' with a title substring (or a class name like 'QMessageBox', or text of a title-less message box). QWidget.grab() paints offscreen, so it works headless and needs no screen-recording permission; reviewer/editor webview content is included. overlays=true (default) also paints other visible windows over that area (an add-on's frameless overlay, tooltips, dialogs) at their screen positions, as a real screenshot would. Saved to path (absolute, .png) or the add-on's user_files/screenshots/ (newest 50 kept); returns the file path, and base64 only with returnBase64=true (maxWidth scales it down first).",
    "guiWindows": "Read-only list of Anki's visible top-level windows and dialogs: title, className, objectName, modal, active, isMain, geometry [x, y, w, h], plus the main window's state (deckBrowser/overview/review) and the active modal dialog's title. Use it to spot a dialog that blocks a test.",
    "guiWebEval": "[devTools] Evaluate JavaScript in one of Anki's webviews and return its JSON value: target reviewer, deckBrowser, overview (each only while showing), editor (the open Edit/Add/Browser editor), bottomBar or toolbar. The source may be statements; the last expression is the value; a Promise is awaited. A JS exception comes back as {ok: false, error, stack}, not as an API error. Waits at most timeoutMs (<= 10000) in a short nested event loop, then [timeout]. Refused with [dev_tools_disabled] while config key devTools is false.",
    "guiMenuAction": "[devTools] Trigger a main-window menu item by its visible text path, e.g. 'Tools/Check Database' ('&' mnemonics, shortcuts and trailing '...' ignored, case-insensitive). Deferred to the next event-loop turn so a dialog it opens doesn't block the reply; an unknown path is [not_found] listing the available paths. Refused with [dev_tools_disabled] while devTools is false.",
    "guiDialogAction": "[devTools] Press a button (by its visible text) in an open dialog, or close it, matching the window by a title substring, else an exact class name ('QMessageBox'), else text inside a title-less message box (macOS message boxes have no title) - how a test dismisses dialogs it opened. Never acts on the main window (use guiExitAnki). Deferred like a human click. Refused with [dev_tools_disabled] while devTools is false.",
    "addonList": "Read-only list of every add-on folder in addons21: folder, name, ankiwebId (numeric folders), enabled, compatible, loaded (imported this session), modifiedMs (newest file), hasConfig, version (when declared).",
    "addonErrors": "Uncaught exceptions recorded since Agent Connect loaded (sys.excepthook and threading.excepthook are wrapped and always chained, so Anki's own error dialog still appears), newest first, each attributed to the add-on folder of the innermost add-on frame (null = Anki itself); plus failedToLoad: enabled add-ons that did not import at startup. sinceMs filters, limit caps (default 20), clear=true empties the buffer after reading. Ring buffer of 200.",
    "addonConfig": "Read an add-on's config (shipped config.json merged with the user's saved keys); with devTools off, values under secret-looking keys (key, token, secret, password, auth, cookie, session, credential) are masked and listed in 'redacted'. With 'set' [devTools]: merge those keys in, refusing keys the add-on's config.json does not ship unless allowNewKeys=true; returns the diff and whether a restart is needed (no live config hook). dryRun=true writes nothing. Agent Connect's own config is refused (the human's to change).",
    "addonSetEnabled": "[devTools] Enable or disable an add-on by folder (takes effect when Anki restarts: restartAnki). Refuses Agent Connect itself (it would cut the API off) and refuses to enable an add-on that conflicts with an enabled one (Anki would disable it with a dialog). dryRun=true writes nothing.",
    "agentLog": "Read the audit trail, newest first: one line per successful, non-dry-run write request (Agent Connect writes and upstream writes like addNote/deleteNotes), with ts, action, param KEYS (never values), integer counts from the result, and the undo entry name (a caller's custom undoLabel is logged as '(custom label)', never its text). Never field content. Config key agentLog (default true) turns recording off; user_files/agent_log.jsonl, rotated at about 5 MB.",
    # --- doctor (rev 24) ---
    "collectionOverview": "One-call 'under the hood' summary (read-only): Anki version, scheduler, FSRS on/off, collection and media sizes, note/card totals, deck tree with due/suspended/total counts, note types with note counts, presets with the decks using them, tag count, last modified. Lists capped at limit, each with its true total.",
    "collectionDoctor": "Read-only health report of the whole collection (or one deck's subtree): findings [{check, kind, severity error|warn|info, count, summary, sampleIds (capped at sampleLimit), fix: {action, params}, manualHint}]. Checks: databaseIntegrity, missingMedia, brokenClozes, emptyCards, duplicateNotes, emptyFirstField, largeFields, leeches, deckPresets, overdue, filteredDecks, emptyDecks, noteTypes, unusedTags, unusedMedia, largeMedia; pass checks=[...] for a subset. A clean collection returns no findings.",
    "findDuplicateNotes": "Anki's Browse > Notes > Find Duplicates as data: groups of notes sharing the same (HTML-stripped) value in fieldName, optionally within a search. tagDuplicates=true adds the GUI's own 'duplicate' tag to every listed note as one undoable batch (dryRun previews).",
    "leechReport": "Read-only list of leech cards (Anki's 'leech' tag, or lapses at the home preset's leech threshold; minLapses overrides) with lapses, ease or FSRS difficulty, last review and short stripped fields, for rewriting. Most-lapsed first.",
    "checkDatabase": "Anki's own Tools > Check Database, after taking a fresh backup (refuses to run without one). If the read-only prediction finds a repair that forces a full sync, a real run needs acceptFullSync=true. Reports Anki's problem lines, the backup path, and whether the next sync must be a FULL sync. Not undoable (Anki clears the undo stack): the backup is the way back. dryRun runs only the read-only checks that predict it.",
    "checkMedia": "Anki's own Tools > Check Media: missing and unused files (capped lists + counts). The real check MUTATES: it renames files with invalid names and turns pasted base64 (data:) images into media files, rewriting the notes involved, and clears the undo stack; renamed/notesModified report exactly that. dryRun=true is a read-only scan that predicts it.",
    "trashUnusedMedia": "Move unused media files (all, or the names given) into Anki's media trash, where Check Media > Restore Deleted (restoreTrashedMedia) brings them back. Refuses the whole call if any name is still referenced. Not on Anki's undo stack. dryRun lists exactly what would move, with bytes.",
    "restoreTrashedMedia": "Check Media > Restore Deleted: move every file in Anki's media trash back into the media folder (a name taken by a different file is restored under a hashed name, reported in renamedOnConflict). dryRun lists the trash.",
    "workloadForecast": "Read-only: review and learning cards due per day for the next N days (from each card's due date; no daily limits applied, no simulation, new cards excluded), plus how many are overdue now.",
    # --- tuning (rev 24) ---
    "deckPresetReport": "Read-only: every deck options preset with the settings updateDeckPreset can change (new/day, reviews/day, learning/relearning steps, max interval, desired retention, bury, gather/sort/review order, leech, graduating intervals), FSRS params present (count + version; includeParams=true lists them), and the decks using it (count + first 20 names). fsrsEnabled is collection-level.",
    "updateDeckPreset": "Change settings of ONE preset (presetId or presetName) through the deck options Save path (update_deck_configs): validated set {camelCase keys}, unknown keys and out-of-range values refused with the supported list, old->new diff, dryRun, one undo entry. Unlike upstream saveDeckConfig it never wipes Anki's undo history. No-op sets write nothing.",
    "assignDeckPreset": "Point decks (deckNames or deckIds; includeSubdecks=true also their regular subdecks; unlike Anki's Save to All Subdecks, every deck keeps its own new/review limits) at a preset, one undo entry, dryRun lists what would move. Filtered decks are refused (they have no preset). Uses the options screen's own Save, so (as in Anki) new cards are re-positioned when the preset's new-card insertion order differs.",
    "createDeckPreset": "Add a preset from Anki's defaults or cloneFrom (preset id or name), one undo entry, dryRun. Refuses a name already taken (case-insensitive) instead of creating a second preset with the same name; upstream cloneDeckConfigId does neither check and wipes the undo history. No deck is assigned.",
    "fsrsOptimize": "Anki's own FSRS optimizer (Options > Optimize: same search, ignore-before date, relearning-step count) for one preset or all=true, run as a background job: returns {jobId}; poll fsrsJobStatus. Result per preset: reviewCount, currentParams, newParams, evaluation (log loss + RMSE, current vs new) and decision apply|keep_current|insufficient_reviews. Writes only with apply=true, only params that evaluate better (force=true overrides), as one undo entry. dryRun=true returns the plan without running. One preset with too little history ends the job with error code insufficient_reviews.",
    "fsrsSimulate": "Anki's own FSRS workload simulator (the deck options simulator) for one preset at one or more desiredRetention values (default: the preset's own), run as a background job: returns {jobId}; poll fsrsJobStatus. Per retention: total/avg/peak reviews, minutes, new cards, last-30-day averages, memorized at end; series='weekly'|'daily' adds per-period arrays. Optional newCardsPerDay/reviewsPerDay/additionalNewCards what-ifs. Changes no settings or schedules, but like Anki's own simulator it stores computed FSRS memory states on the simulated cards (see preserves).",
    "fsrsJobStatus": "Poll an FSRS job: {jobId, kind, state running|done|error, startedMs, finishedMs, result, error {code, message}}. jobId omitted = the latest job. Jobs live in memory (last 10, lost on restart).",
    "noteTypeReport": "Read-only: note types with note and card counts, fields, templates, sort field, kind (standard/cloze), cloneOf (Anki's 'Name-1a2b3' import clones), unused, ankihubManaged (has an ankihub_id field). Paged with limit/offset; total, truncated, unused and clone counts.",
    "changeNoteType": "Browse > Notes > Change Note Type for noteIds that share ONE note type. fieldMap {oldField: newField|null} and (between two standard types) templateMap {oldTemplate: newTemplate|null} must list every current name on a real run; dryRun=true without them shows Anki's suggested maps. The dry run counts the data loss: non-empty fields dropped, cards deleted (templates removed). SCHEMA CHANGE: the next AnkiWeb sync is a one-way full sync, so a real run refuses with [validation_error] (message names the full sync) unless acceptFullSync=true. Notes of an AnkiHub-managed type (ankihub_id field) are refused unless allowAnkiHubNotes=true. One undo entry, which also clears the full-sync mark if nothing else changed the schema.",
    "plusInfo": "Self-description. Save tokens: detail='brief' gives one line per action (~2k tokens); actions=['name', ...] gives full docs for just those (upstream names too). With no params: name/version/specRevision/action list plus per-action actionDocs (summary + params + returns, plus 'preserves' on side-effectful actions: what the action does NOT touch), an 'errorCodes' map, 'effectiveConfig' (the SPEC 27 knobs resolved for THIS install at call time, each {value, source}), 'instance' (this Anki process's pid and when Agent Connect loaded, so a caller can tell a restarted Anki from the old one), and a 'recipes' list of named call patterns; works before a profile is open.",
}


# plusInfo detail='brief' (SPEC 39): one line per action. The first
# sentence of the summary, capped, so the whole catalog costs ~2k tokens.
PLUS_INFO_BRIEF_SUMMARY_MAX = 120
PLUS_INFO_BRIEF_NEXT = (
    "This is the brief catalog. Before calling an action, get its params, "
    "return shape and side effects with plusInfo {\"actions\": [\"name\", ...]} "
    "(upstream AnkiConnect names work too). Errors look like '[code] message'; "
    "call plusInfo with no params for everything at once (~20k+ tokens).")


def brief_summary(text, limit=PLUS_INFO_BRIEF_SUMMARY_MAX):
    """First sentence of an action summary, capped at `limit` chars."""
    text = ' '.join(text.split())
    match = re.search(r'(?<=[.!?])\s', text)
    first = text[:match.start()] if match else text
    if len(first) > limit:
        first = first[:limit - 1].rstrip() + '\u2026'
    return first

# plusInfo actionDocs 'returns' (SPEC 4.9, revision 13 — round-3 field feedback
# ASK 1). actionDocs documented INPUTS and nothing else, so callers guessed
# output shapes and took KeyErrors (measured: 'entries' guessed for queryRevlog,
# which returns {rows,total,truncated,nextOffset}; a bare list guessed for
# renderCard, which returns {cards:[...]}). One shape sketch per action, in the
# same JSON-flavored shorthand as the params strings: `key: type` pairs, `|`
# for alternatives, `[...]` for arrays of the enclosed item shape. Conditional
# and mode-dependent keys are named inline. Every PLUS_ACTIONS name must be
# present (locked by a test alongside PLUS_ACTION_SUMMARIES).
PLUS_ACTION_RETURNS = {
    "bulkAddNotes":
        "{added: [noteId], suspended: [cardId], skipped: [{index, reason}], undoEntry: str|null} "
        "— 'suspended' is ALWAYS present and lists the cards this call left SUSPENDED (SPEC 27: "
        "the 'suspend' param defaults to config key 'suspendNewCards', which SHIPS false — so a "
        "stock install returns [] here, and a non-empty list means the caller passed suspend=true "
        "or this install's config switched the key on; plusInfo's effectiveConfig reports the "
        "resolved value). "
        "dryRun=true instead returns {wouldAdd: int, wouldSuspend: bool, skipped: [{index, "
        "reason}], undoEntry: null} — wouldSuspend is the resolved DECISION, not a count, because "
        "card ids do not exist until a real add.",
    "bulkUpdateNoteFields":
        "{updated: [noteId], unchanged: [noteId], skipped: [{index, reason}], suspensionPreserved: "
        "bool, schedulingPreserved: bool, undoEntry: str|null} — suspensionPreserved/"
        "schedulingPreserved (SPEC 31.2) are POST-CHECKS, not promises: the written notes' cards "
        "(queue, due, ivl) are snapshotted before the writes and re-read after, in the same call; "
        "false means scheduling/suspension state actually moved (a field edit never should — "
        "treat it as an alarm). Both always present on the real response (true on a zero-write "
        "batch). dryRun=true returns {wouldUpdate: [noteId], unchanged, skipped, undoEntry: null} "
        "— no post-check keys, nothing was written — and "
        "dryRun+diff=true adds {preview: [{noteId, field, before, after}], previewTruncated: bool} "
        "where field is a notetype field name or the literal '__tags__' for a tags-only change.",
    "bulkAddTags":
        "{updated: [noteId], skipped: [{index, reason}], undoEntry: str|null} — "
        "dryRun=true returns {wouldUpdate: [noteId], skipped, undoEntry: null}.",
    "addImageOcclusionNote":
        "{noteId: int, cardIds: [int], undoEntry: str}",
    "getImageOcclusionNote":
        "{imageFilename: str, occlusions: [{ordinal, shape, left, top, width, height, "
        "properties?} for rects | {ordinal, shape, properties} for ellipse/polygon/text], "
        "header: str, backExtra: str, tags: [str], occludeInactive: bool} — DISCRIMINATE ON "
        "'left', NOT on the absence of 'properties': a rect carries 'properties' too whenever "
        "the backend returned keys beyond the four geometry ones, and every rect this add-on "
        "creates with the default hideAllGuessOne=true has properties {\"oi\": \"1\"} "
        "(editor-made rects may also carry 'angle'/'fill'). left/top/width/height are floats; "
        "everything inside 'properties' is a raw backend string.",
    "updateImageOcclusionNote":
        "{undoEntry: str|null} — null when nothing actually changed (no write, no undo entry).",
    "queryRevlog":
        "{rows: [{id, cardId, noteId, ease, interval, lastInterval, factor, timeMs, type, "
        "reviewedAt}], total: int, truncated: bool, nextOffset: int|null} — NOT 'entries'; "
        "total is the full match count, rows is the page.",
    "createBackup":
        "{created: bool} — false means the backend declined because nothing changed since the "
        "last backup, which is a normal outcome and not an error.",
    "cropImage":
        "{newFilename: str, width: int, height: int, notesUpdated: [noteId], undoEntry: str|null}",
    "cropImageOcclusionImage":
        "{newFilename: str, occlusionsKept: int, occlusionsClipped: int, occlusionsDropped: int, "
        "cardIds: [int], undoEntry: str}",
    "renderCard":
        "{cards: [{cardId, question, answer, deckName, modelName, notetype, ord} | "
        "{cardId, error}]} — each card also carries 'css' when cssMode='perCard', and the "
        "response gains a top-level {cssByNotetype: {notetypeName: css}} ONLY when "
        "cssMode='byNotetype'. Per-card render failures are {cardId, error} entries inside "
        "'cards', not a raised error.",
    "notesSlim":
        "{total: int, notes: [{noteId, modelName, tags: [str], fields: {name: value}, "
        "truncatedFields: [name]}], missing: [noteId], nextOffset: int|null} — under noteIds, "
        "total counts the ids FOUND and missing lists the ids that no longer exist "
        "(len(noteIds) == total + len(missing) on every page); under query, total is the match "
        "count and missing is always []. nextOffset is null when no further page can return a note. COST: total/missing are window-independent, so the noteIds path re-scans the WHOLE id list on EVERY page — a full paged pass is O(N^2/L) (~103 ms added at 5,000 ids / limit 200, ~1.7 s at 20,000). Read total/missing off the first page and carry them.",
    "mediaThumbnails":
        "{thumbnails: [{filename, data, width, height} | {filename, error}]} — data is base64, "
        "per-file failures are {filename, error} entries, never a raised error.",
    "mediaExists":
        "{results: [{filename, exists: bool, actualName: str|null}]} — input order and duplicates "
        "preserved. actualName is non-null only when the filesystem matched case-insensitively "
        "(macOS/Windows): the name as actually stored. A non-null actualName means the requested "
        "spelling will 404 on AnkiWeb/Linux/iOS.",
    "storeMediaFilesBulk":
        "{stored: [{requested, actual} | {requested, error}]} — input order. actual != requested "
        "reveals anki's dedup/rename decision (same name + different bytes gets a SHA-1 suffix).",
    "bulkSuspend":
        "{changed: int, changedIds: [cardId], undoEntry: str|null} — a data no-op returns "
        "changed 0, changedIds [] and undoEntry null (nothing is written).",
    "bulkSetDueDate":
        "{changed: int, changedIds: [cardId], unsuspended: [cardId], unburied: [cardId], "
        "resuspended: [cardId], undoEntry: str|null} — all three id lists are ALWAYS present ([] "
        "when empty). unsuspended/unburied list the cards this call RESURRECTED (anki's "
        "set_due_date turns suspended and buried cards into normal review cards); 'resuspended' "
        "lists the ones it then PUT BACK because preserveSuspended was on (SPEC 27: config key "
        "'preserveSuspendedOnReschedule', ships true — plusInfo's effectiveConfig has this "
        "install's resolved value), re-read from the post-op queues. They are DURING-the-call facts, not final state: "
        "the cards left revived are unsuspended MINUS resuspended, and buried cards are never "
        "re-buried. This action always writes; it never suppresses no-ops. dryRun=true instead "
        "returns {wouldChange: int, wouldChangeIds: [cardId], wouldUnsuspend: [cardId], "
        "wouldUnbury: [cardId], wouldResuspend: [cardId], undoEntry: null} — a prediction from "
        "the pre-state that writes nothing.",
    "exportDeckApkg":
        "{path: str, sizeBytes: int, notesExported: int, warnings: [{code, count, decks: "
        "{filteredDeckName: cardCount}, ...}]} — path is the file actually written (never an "
        "overwrite; a serial suffix is added if needed), so read it rather than assuming the "
        "requested outPath. 'warnings' (revision 17) is ALWAYS present and [] on a clean "
        "export; it is non-empty only when allowFilteredOmission=true let a flagged export "
        "proceed, with up to two entries: {code: 'cards_in_filtered_decks', count, decks, "
        "notesOmitted} — cards whose in-scope home deck could not save them from a filtered "
        "deck (omitted from the package, or shipped scheduling-reset into a recreated "
        "deck), notesOmitted being the notes that vanish entirely — and {code: "
        "'foreign_cards_in_scope_filters', count, decks} — cards homed OUTSIDE the export "
        "scope that SHIPPED anyway because they sit in a filtered deck nested inside it "
        "(scheduling-reset, filter recreated as a regular deck). The DEFAULT never exports "
        "in either state: it raises [cards_in_filtered_decks] instead.",
    "syncStatus":
        "{loggedIn: bool, job: {state, startedMs, result, error}, mediaSyncing: bool, "
        "mediaSecondsSinceLastSync: int, lastSyncMs: int|null, modMs: int|null, "
        "required: 'no_changes'|'normal_sync'|'full_sync_required'|'not_logged_in'|"
        "'unknown_no_network'|'offline'|'auth_failed'|'error'|null, serverChecked: bool} — "
        "serverChecked is true ONLY when this call completed a network round trip; false always "
        "means 'not verified by this call', never 'the server says no'.",
    "syncNow":
        "{started: true, mediaSync: bool} on start, or {started: false, reason: "
        "'collection_unavailable'|'not_logged_in'|'already_syncing'|'media_sync_in_progress'} — "
        "a refusal is a normal response, NOT an error. Poll syncStatus for the outcome.",
    "ankihubStatus":
        "{installed: bool, enabled: bool, loggedIn: bool, addonVersion: str|null, "
        "testedAddonVersion: str, appUrl: str|null, decks: [{ankihubDeckId, ankiDeckId, name, "
        "userRelation, isAnkingDeck}], compatible: bool} — plus {problems: [str]} only when "
        "compatible is false.",
    "ankihubSuggestNoteUpdate":
        "{result: 'success'|'noChanges'|'emptyFirstField'|..., comment: str} — comment is the "
        "text actually submitted (rationale + folded source line).",
    "ankihubSuggestNewNote":
        "{result: 'success'|'noChanges'|'emptyFirstField'|..., resubmittedAsChange: bool} — "
        "resubmittedAsChange true means the note already existed on AnkiHub and the call was "
        "automatically retried as a change suggestion.",
    "ankihubStageOptionalTagSuggestion":
        "{tagged: [noteId], alreadyTagged: [noteId], ankihubDeckId: str, browserOpened: bool, "
        "nextStep: str, undoEntry: str|null} — 'tagged' lists the notes this call actually "
        "wrote the tag onto (ONE undo entry, default 'Agent Connect: Stage Optional Tag'); "
        "'alreadyTagged' the ones that carried it before, so re-staging the same set is a "
        "reported no-op write (undoEntry null) that still reopens the Browser selection. "
        "browserOpened true = the Browser now shows exactly the staged notes; nextStep spells "
        "out the human's remaining move: 'right-click the selection -> AnkiHub -> Suggest "
        "Optional Tags'. NOTHING has been sent to AnkiHub when this returns — and nothing "
        "ever is by this action: submission (and even opening AnkiHub's dialog) is the "
        "human's click. Re-running the identical call is always safe: already-tagged notes "
        "are skipped. dryRun=true instead returns {wouldTag: [noteId], alreadyTagged, "
        "ankihubDeckId, wouldOpenBrowser: true, undoEntry: null} — the full validation chain "
        "runs (params, add-on compatibility, login, note existence, single-deck) but nothing "
        "is written and nothing opens.",
    "checkDeckIntegrity":
        "{missingMedia: [{noteId, field, filename}], unbalancedCloze: [{noteId, field}], "
        "clozeCardMismatch: [{noteId, expectedOrds, actualOrds}], clozeNotesWithoutCloze: "
        "[noteId], orphanMediaCollectionWide: [filename]|null, orphanMediaCount: int|null, "
        "orphanMediaTruncated: bool, notesChecked: int} — every list is DECK-SCOPED except "
        "orphanMediaCollectionWide, which is COLLECTION-WIDE and capped at orphanMediaLimit "
        "(default 100); orphanMediaCount is the true uncapped total. Both orphan fields are null "
        "unless includeOrphanMedia=true.",
    "bulkReplaceInFields":
        "{changed: [noteId], matchesTotal: int, unchanged: [noteId], skipped: [{noteId, reason}], "
        "suspensionPreserved: bool, schedulingPreserved: bool, undoEntry: str|null} — "
        "suspensionPreserved/schedulingPreserved (SPEC 31.2) are the same before/after "
        "(queue, due, ivl) post-check bulkUpdateNoteFields carries: verified facts about the "
        "written notes' cards, always present on the real response, false = alarm. dryRun=true "
        "instead returns {wouldChange: [noteId], matchesTotal, "
        "unchanged, skipped: [{noteId, reason}], preview: [{noteId, before, after}], "
        "previewTruncated: bool, undoEntry: null}. before/after are raw field HTML. NOTE the "
        "deliberate deviation from every other action's skipped[]: entries here are keyed "
        "noteId, NOT index — the query path has no meaningful input index.",
    "undoStatus":
        "{undo: str|null, redo: str|null, lastStep: int} — null (never '') when there is nothing "
        "to undo/redo. lastStep is anki's monotonic undo-step counter: snapshot it, run a write, "
        "call again — it advances iff an undo entry was really created.",
    "renameDeck":
        "{renamed: [{from, to}], configPreserved: bool, cardsAffected: int, undoEntry: str|null} "
        "— 'renamed' covers the deck AND every descendant, re-read from the collection AFTER the "
        "op (stored spellings, so it reports what actually happened, not what was asked). "
        "configPreserved is an actual post-check that every renamed deck kept its options-preset "
        "id (deck ids are stable across a rename, so true is the structural expectation; the "
        "manual create/move/delete workaround is the thing that resets presets). cardsAffected "
        "counts cards homed in or visiting the subtree (odid-aware). A byte-identical newName is "
        "a data no-op: {renamed: [], configPreserved: true, cardsAffected: 0, undoEntry: null}. "
        "REAL vs DRY key sets, side by side (SPEC 31.4): real {renamed, configPreserved, "
        "cardsAffected, undoEntry} / dry {wouldRename, configWillBePreserved, cardsAffected, "
        "undoEntry: null}. dryRun=true returns {wouldRename: [{from, to}], configWillBePreserved: "
        "true, cardsAffected, undoEntry: null} — a prediction from the pre-op names. "
        "configWillBePreserved is a STATIC contract statement (always true): preset/description/"
        "collapse survival is a property of the in-place rename path itself (deck ids are stable "
        "across it), NOT a post-check — the real run's configPreserved is the post-check. The "
        "same [duplicate]/[deck_not_found]/"
        "[invalid_param] refusals (occupied target; un-normalized newName) fire on the dry "
        "path too, so the prediction is exactly what the real call would land.",
    "bulkSetFlag":
        "{updated: [cardId], unchanged: [cardId], undoEntry: str|null} — 'unchanged' lists the "
        "cards that ALREADY carried the requested flag (read from their real pre-op values); "
        "cardIds are deduplicated and unknown ids silently dropped (same precheck contract as "
        "bulkSuspend). A data no-op returns updated [], undoEntry null, nothing written. "
        "dryRun=true returns {wouldUpdate: [cardId], unchanged, undoEntry: null}.",
    "renameTag":
        "{notesUpdated: int, tagsRewritten: [{from, to}], merged: [str], undoEntry: str|null} — "
        "notesUpdated is the backend's own changed-note count; tagsRewritten pairs are re-read "
        "from the post-op tag registry (a merge reports the spelling that actually won). "
        "'merged' names the pre-existing tags this rename folded into (tree merge, pre-op "
        "observation). A match carried by NO note (a ghost tag left registered after its notes "
        "were deleted) is not renamed by the backend; an all-ghost match returns notesUpdated 0, "
        "tagsRewritten [] and undoEntry null with nothing written. REAL vs DRY key sets, side "
        "by side (SPEC 31.4): real {notesUpdated, tagsRewritten, merged, undoEntry} / dry "
        "{notesUpdated, wouldRewrite, merged, undoEntry: null}. dryRun=true returns "
        "{notesUpdated: int, wouldRewrite: [{from, to}], merged, undoEntry: null} — the preview "
        "that proves prefix safety: lab1 -> lab01 lists lab1 and lab1::* only, never lab10. "
        "Dry notesUpdated is a PREDICTION: the count of notes CARRYING the affected tags "
        "(anki's own tag search, the ghost gate's read — counted without writing), where the "
        "real run reports the backend rename op's own changed-note count; rust-unicase vs "
        "python-casefold drift is the only way they can differ (same documented approximation "
        "as wouldRewrite).",
    "filteredDeckReport":
        "{filteredDecks: [{filteredDeck: str, filteredDeckId: int, cardCount: int, "
        "homeDecks: {homeDeckName: count}}], totalCards: int} — one row per filtered deck, "
        "name-sorted. Unscoped: every filtered deck in the collection, empty ones included "
        "(cardCount 0, homeDecks {}). deckName naming a REGULAR deck: only cards whose HOME "
        "deck lies in that subtree are counted, rows without such cards are dropped, and "
        "totalCards is the home-side count exportDeckApkg's fail-closed check would trip on "
        "(that check also flags foreign-homed cards inside the scope's own nested filters, "
        "which a scoped report does not count — check the unscoped rows for those). "
        "deckName naming a FILTERED deck: just that deck's full row. Read-only; a home name "
        "of '[no deck]' is anki's own label for a dangling odid (database damage).",
    "emptyFilteredDeck":
        "{returned: int, homeDecks: {homeDeckName: count}, undoEntry: str|null} — 'returned' "
        "is the cards actually sent home: the pre-op residency count cross-checked against "
        "the post-op count of cards still in the filter. homeDecks is where they went, from "
        "the cards' odid read BEFORE the op (afterwards odid is 0). An already-empty "
        "filtered deck is a data no-op: {returned: 0, homeDecks: {}, undoEntry: null} with "
        "nothing written — the backend would happily create an empty undo entry there "
        "(probe-verified), so this action gates before creating one. dryRun=true returns "
        "{wouldReturn: int, homeDecks, undoEntry: null}.",
    "createFilteredDeck":
        "{deckId: int, name: str (the deck's ACTUAL saved name, read back post-op), "
        "cardsGathered: int (post-op residency count — an observation, not the ask), terms: "
        "[{search (saved and echoed NORMALIZED by anki's own parser), limit, order, eligible (cards the term could gather right now: "
        "matches minus suspended, buried, and other-filter cards)}], undoEntry: str} — ONE "
        "undo entry; a single undo deletes the deck AND returns every gathered card. Missing "
        "'::' parents are created as REGULAR decks inside the same entry (probe-verified). "
        "dryRun=true returns {wouldCreate: bool (false predicts the real call's "
        "[validation_error]: zero gatherable cards), wouldGather: int, exact: bool, "
        "wouldGatherMin: int, wouldGatherMax: int, name, terms, undoEntry: null} and provably "
        "writes nothing. wouldGather is EXACT for a single filter (probe-verified formula: "
        "min(limit, eligible)); with a secondFilter it is exact unless the terms overlap "
        "under a binding first limit — anki then decides the split by gather order (RANDOM "
        "is nondeterministic), so wouldGather reports the UPPER bound and the min/max pair "
        "brackets every possible outcome.",
    "rebuildFilteredDeck":
        "{cardsGathered: int (post-op residency count; the backend's OpChangesWithCount.count "
        "agrees — the DB read is what gets reported), returnedFirst: int (pre-op residency: "
        "the cards the rebuild first sent home), undoEntry: str|null} — anki empties then "
        "regathers as ONE op; a single undo restores the previous membership. "
        "Rebuild-to-zero (deck held cards, saved terms now match nothing) succeeds with "
        "cardsGathered 0 and the deck left empty. An EMPTY deck whose saved terms would also "
        "gather 0 is a data no-op: {cardsGathered: 0, returnedFirst: 0, undoEntry: null}, "
        "nothing written. dryRun=true returns {wouldReturn: int, wouldGather: int, exact: "
        "bool, wouldGatherMin: int, wouldGatherMax: int, terms: [{search, limit, order, "
        "eligible}], termsIgnored: int (saved terms beyond the two anki actually gathers), "
        "undoEntry: null} — same bounds semantics as createFilteredDeck, except the deck's "
        "OWN cards count as eligible (they are re-gatherable).",
    "getEmptyCards":
        "{notes: [{noteId, ords: [int], willDeleteCards: [cardId], protectedCard: "
        "cardId|null}], total: int} — one entry per note that has empty cards, in anki's own "
        "report order. ords are the empty cards' template/cloze ordinals, aligned with the "
        "note's empty cards in the backend's order; willDeleteCards are the card ids "
        "deleteEmptyCards would really delete; protectedCard is non-null exactly when EVERY "
        "card of the note is empty — that first card would be kept (its ordinal is ords[0]; "
        "it appears in no willDeleteCards). total counts the notes listed. With deckName, "
        "notes with at least one empty card HOMED in that subtree (odid-aware) are listed — "
        "a listed note still reports ALL its empty cards, because deletion acts per note and "
        "empty siblings can sit in other decks. Read-only: no undo entry.",
    "deleteEmptyCards":
        "{cardsDeleted: int, deletedCardIds: [cardId], notesAffected: int, protected: "
        "[{noteId, cardId}], notesPreserved: bool, skipped: [{noteId, reason}], undoEntry: "
        "str|null} — mirrors anki's own Empty Cards dialog with 'keep notes' ON (its shipped "
        "default): an all-empty note keeps its first card, listed in 'protected', and the "
        "note itself is never deleted — notesPreserved is an actual post-check that every "
        "protected note still exists, not an assumption. noteIds=null deletes what the live "
        "report finds; explicit ids not in the report land in skipped with reason 'no empty "
        "cards' or 'note was not found' (keyed noteId — the bulkReplaceInFields precedent). "
        "An all-protected or empty target set is a data no-op: cardsDeleted 0, undoEntry "
        "null, nothing written. dryRun=true returns {wouldDelete: [cardId], notesAffected, "
        "protected, skipped, undoEntry: null}.",
    "firstAidStatus":
        "{file: str|null (the chosen PDF's file NAME only, never its folder path; null when "
        "none is chosen), pageCount: int (0 until the PDF has been opened), ready: bool (indexed "
        "and searchable), progress: number 0..1 (share of its pages indexed; 1 once ready), "
        "problem: null|'missing'|'scan'|'password'|'unavailable'} — 'missing': the chosen file "
        "is not there any more; 'scan': no text to search (or not readable as a PDF at all); "
        "'password': password-protected; 'unavailable': PyQt6.QtPdf can't load in this Anki "
        "(reported even with no PDF chosen). A problem means ready stays false; choosing "
        "another file (firstAidPick) is the way out of the first three.",
    "firstAidPick":
        "{file, pageCount, ready, progress, problem} (firstAidStatus's shape) for the PDF just "
        "chosen (indexing has started: ready is usually false at first — poll firstAidStatus), "
        "or {cancelled: true} when the human closed the dialog without choosing (config "
        "unchanged). With problem 'unavailable' no dialog was opened.",
    "firstAidFind":
        "{ready: bool, progress: number 0..1, near: int (12: pages a viewer may turn to either "
        "side of a topic's own), pageCount: int, pages: {tag: {page: int (0-based page index), "
        "label: str (the page number PRINTED on that page, e.g. '133')} | null}} — keyed by "
        "each tag exactly as sent; null = not a First Aid topic tag, or no page of the PDF has "
        "it. pages is {} while ready is false (not indexed yet, no PDF chosen, or a problem — "
        "firstAidStatus says which).",
    "firstAidPage":
        "{type: 'image/png', data: str (base64 PNG, 1400 px wide), page: int (as asked), "
        "label: str (the page number printed on it), pageCount: int} — with 'tag', that "
        "topic's headings (then its parent's) are lightly highlighted where they appear on "
        "this page; nothing is highlighted on a page that doesn't have them.",
    "restartAnki":
        "{scheduled: true, pid: int (THIS Anki process; the reopened one has a new pid), "
        "relaunch: {app: str} (the .app bundle being reopened) | {bundleId: str} (when the "
        "running Anki is not inside a .app, macOS opens it by bundle id), syncOnClose: bool, "
        "reopenSyncs: bool (auto sync is on and you are logged in to AnkiWeb, so Anki's own "
        "sync-on-open will run), closeInMs: int, giveUpSecs: int (the helper stops waiting "
        "for Anki to exit after this long and reopens nothing)} — or {scheduled: false, "
        "reason: 'already_scheduled', pid} while one is pending (a normal response, NOT an "
        "error). dryRun=true: {dryRun: true, wouldRestart: true, pid, relaunch, syncOnClose, "
        "reopenSyncs, giveUpSecs}, nothing done.",
    # --- tuning (rev 24) ---
    "deckPresetReport":
        "{fsrsEnabled: bool, presets: [{id, name, newPerDay, reviewsPerDay, learningSteps: "
        "[minutes], relearningSteps: [minutes], maximumInterval, desiredRetention, buryNew, "
        "buryReviews, buryInterdayLearning, newCardGatherPriority, newCardSortOrder, "
        "reviewOrder, leechThreshold, leechAction, graduatingIntervalGood, "
        "graduatingIntervalEasy, minimumLapseInterval, fsrsParamsVersion: 6|5|4|null, "
        "fsrsParamsCount: int, fsrsParams?: [number] (includeParams=true), decks: {total, "
        "names: [str] (first 20), truncated}}], total: int, supportedKeys: [str]}",
    "updateDeckPreset":
        "{presetId, name, changed: [{key, old, new}], undoEntry: str|null} — changed is "
        "re-read after the save; [] with undoEntry null when every value already matched "
        "(nothing written). dryRun=true: {presetId, name, wouldChange: [{key, old, new}], "
        "undoEntry: null}.",
    "assignDeckPreset":
        "{presetId, name, assigned: [{deck, deckId, oldPresetId, newPresetId}], alreadyUsing: "
        "[deck name], allLanded: bool (post-check), undoEntry: str|null} — undoEntry null and "
        "assigned [] when every deck already used the preset. dryRun=true: {presetId, name, "
        "wouldAssign: [{deck, deckId, oldPresetId}], alreadyUsing, undoEntry: null}.",
    "createDeckPreset":
        "{presetId: int, name, clonedFrom: str|null (null = Anki's defaults), settings: "
        "{deckPresetReport keys}, undoEntry: str}. dryRun=true: {wouldCreate: name, "
        "clonedFrom, settings, undoEntry: null}.",
    "fsrsOptimize":
        "{started: true, jobId: str, kind: 'fsrsOptimize'} | {started: false, reason: "
        "'job_running', jobId} (one FSRS job at a time). The job's result (fsrsJobStatus): "
        "{fsrsEnabled, presets: [{presetId, name, search, reviewCount (trainable reviews), "
        "currentParams: [number], newParams: [number], healthCheckPassed?, evaluation: "
        "{current: {logLoss, rmse}, new: {logLoss, rmse}, currentIs: 'preset'|"
        "'fsrs_defaults'}|null, decision: 'apply'|'keep_current'|'insufficient_reviews', "
        "applied: bool}], applied: [presetId], undoEntry: str|null}. dryRun=true (synchronous, "
        "nothing run): {dryRun: true, fsrsEnabled, wouldOptimize: [{presetId, name, search, "
        "currentParamsCount, ignoreRevlogsBeforeMs}], apply, undoEntry: null}.",
    "fsrsSimulate":
        "{started: true, jobId, kind: 'fsrsSimulate'} | {started: false, reason: "
        "'job_running', jobId}. The job's result: {presetId, name, search, paramsSource: "
        "'preset'|'fsrs_defaults', currentDesiredRetention, days, newCardsPerDay, "
        "reviewsPerDay, additionalNewCards, results: [{desiredRetention, totalReviews, "
        "totalNewCards, totalMinutes, avgReviewsPerDay, avgMinutesPerDay, peakReviewsPerDay, "
        "last30AvgReviewsPerDay, last30AvgMinutesPerDay, memorizedAtEnd, series?: {reviews, "
        "newCards, minutes} (weekly sums or daily values)}]}.",
    "fsrsJobStatus":
        "{jobId, kind: 'fsrsOptimize'|'fsrsSimulate', state: 'running'|'done'|'error', "
        "startedMs, finishedMs: int|null, result: object|null (the action's job result; kept "
        "on insufficient_reviews too), error: {code, message}|null} — job error codes: "
        "insufficient_reviews, sync_in_progress, validation_error (preset changed while the "
        "optimizer ran), batch_reverted, internal.",
    "noteTypeReport":
        "{noteTypes: [{id, name, kind: 'standard'|'cloze', noteCount, cardCount, fields: [str], "
        "templates: [str], sortField: str|null, cloneOf: str|null, ankihubManaged: bool, "
        "unused: bool}], total, truncated, unused: int, clones: int} — name-sorted, paged by "
        "limit (default 200)/offset.",
    "changeNoteType":
        "{noteCount, from: {id, name}, to: {id, name}, fieldMap: {old: new|null}, "
        "fieldMapSource: 'caller'|'anki_suggestion', templateMap: {old: new|null}|null (null "
        "unless both types are standard), templateMapSource, newFieldsLeftEmpty: [str], "
        "fieldsDropped: [{field, notesWithContent}], cardsToDelete, reviewCardsToDelete, "
        "revlogRowsOfDeletedCards, warnings: [str] (DATA LOSS lines), fullSyncRequired: true, "
        "fullSyncAlreadyPending: bool, undoEntry} — a real run adds changed (notes now of the "
        "new type, post-check) and cardsDeleted (post-check); dryRun has undoEntry null.",
    "plusInfo":
        "{name: str, version: str, specRevision: int (the SPEC revision this build "
        "implements; version's minor moves whenever DEFAULT BEHAVIOR does, so a cached "
        "plusInfo can detect it), apiVersion: int, actions: [str], actionDocs: {action: "
        "{summary, params, returns, preserves?}} — 'preserves' (SPEC 31.1) appears only on "
        "side-effectful actions and states what the action does NOT touch. errorCodes: {code: "
        "{retryable: bool, reachable: bool, meaning: str}}, errorPrefixNote: str, "
        "effectiveConfig: {suspendNewCards: {value: bool, source: "
        "'user_config'|'shipped_default'}, preserveSuspendedOnReschedule: {value, source}, "
        "devTools: {value, source}, agentLog: {value, source} (SPEC 36)} — "
        "the SPEC 27 knobs RESOLVED for THIS install at call time, through the same config "
        "ladder the write actions use (SPEC 31.3): source 'user_config' means the key sits in "
        "the user's SAVED add-on config — saving Anki's config dialog once stores every key, "
        "after which both legitimately report it — and with no aqt.mw (headless) both report "
        "the shipped default. instance: {pid: int (this Anki process), loadedMs: int (epoch "
        "ms when Agent Connect loaded, about when Anki started)} — a different pid means Anki "
        "restarted (SPEC 35). recipes: [{name, description, example}], docs: {plus, upstream, "
        "upstreamSource}} With detail='brief': {name, version, specRevision, apiVersion, detail: 'brief', actions: {action: one-line summary}, recipes: [name], effectiveConfig, instance, tools? ({dir, 'ac.py': what it is, 'anki_sandbox.py': what it is}; only when the helper scripts that ship in the download are present), next: str}. With actions=[...]: {name, version, specRevision, apiVersion, actionDocs for just those, upstreamActions?: {action: {params, docs}}, errorCodes: {code: {retryable}}, errorPrefixNote, recipes: [only those naming them]}.",
    # --- doctor (rev 24) ---
    "collectionOverview":
        "{ankiVersion, scheduler: 'v3', fsrs: bool, today: 'YYYY-MM-DD', collectionBytes, media: "
        "{files, bytes, subfolders, trashFiles, trashBytes}, notes, cards, cardsByQueue: {new, "
        "learning, review, suspended, buried}, decks: [{name, new, learn, review, suspended, total, "
        "filtered?}] (top levels first; due counts are Anki's deck-list numbers, limits applied; "
        "suspended/total include subdecks), deckTotal, decksTruncated, noteTypes: [{name, notes, "
        "cloze}], noteTypeTotal, noteTypesTruncated, presets: [{name, id, deckCount, decks (first 5), "
        "newPerDay, reviewsPerDay}], presetTotal, presetsTruncated, tags: int, lastModifiedMs, "
        "lastSyncMs, schemaModifiedMs, elapsedMs}",
    "collectionDoctor":
        "{scope: deckName|null, checks: [run], findings: [{check, kind, severity, count, summary, "
        "idType: note|card|deck|file|tag|notetype|preset, sampleIds (first sampleLimit; names for "
        "non-note/card types), truncated, fix: {action, params}|null, manualHint: str|null, "
        "breakdown?: {key: count}}], counts: {error, warn, info}, healthy: bool (no error/warn), "
        "notesInScope, elapsedMs, collectionWide?: [checks that ignored the deck scope]} — "
        "findings sorted error > warn > info. fix params come in their dry-run form where the "
        "action has one: run it, read the preview, then repeat with dryRun=false.",
    "findDuplicateNotes":
        "{groups: [{value (stripped, first 120 chars), noteIds}] (largest first, first limit), "
        "totalGroups, totalNotes, truncated, undoEntry: null} — with tagDuplicates=true also {tag, "
        "alreadyTagged, tagged, undoEntry} (dryRun: wouldTag instead of tagged, undoEntry null). "
        "Tagging covers EVERY duplicate note, not just the returned groups.",
    "leechReport":
        "{cards: [{cardId, noteId, deck (home), lapses, reps, suspended, tagged (has the leech "
        "tag), lastReviewMs|null, fields: {name: short stripped text} (first two non-empty), "
        "difficultyPct + stabilityDays (FSRS) or easePct (SM-2)}], total, truncated, threshold: "
        "{minLapses, perPreset}}",
    "checkDatabase":
        "{ok: bool (Anki found nothing to fix), problems: [Anki's lines], backupPath, backupCreated "
        "(false = nothing changed since the newest backup, which backupPath names), schemaChanged "
        "(this run forced a full sync), fullSyncRequired (the next sync must be full, including "
        "for reasons that predate this run, e.g. never synced), undoEntry: null, elapsedMs} — "
        "dryRun=true: {dryRun: true, wouldBackup: true, predicted: [doctor findings], "
        "fullSyncLikely, fullSyncRequiredNow, undoEntry: null}.",
    "checkMedia":
        "{missing: [name], missingCount, missingNoteIds, missingNoteCount, unused: [name], "
        "unusedCount, renamed: [{from, to}], renamedCount, notesModified, haveTrash, "
        "schemaChanged, truncated, undoEntry: null} (lists capped at limit) — dryRun=true: "
        "{dryRun: true, missing..., unused..., unusedBytes, wouldRename: [name], "
        "wouldRenameCount, wouldExtractInlineNotes (notes with pasted data: images the real "
        "check turns into media files), emptyFiles, subfolders, haveTrash, truncated, "
        "undoEntry: null}.",
    "trashUnusedMedia":
        "{trashed: [name], trashedCount, bytes, truncated, notMoved: [name], skipped: [{name, "
        "reason}], trashFolder, recoverWith: 'restoreTrashedMedia', undoEntry: null} — dryRun=true: "
        "{dryRun: true, wouldTrash: [name], count, bytes, truncated, skipped, trashFolder, "
        "undoEntry: null}. A referenced name refuses the whole call ([validation_error]).",
    "restoreTrashedMedia":
        "{restored: [name], restoredCount, alreadyPresent (identical copies dropped), "
        "renamedOnConflict: [{from, to}], stillInTrash, truncated, undoEntry: null} — "
        "dryRun=true: {dryRun: true, wouldRestore: [name], count, bytes, conflicts: [name], "
        "conflictCount, truncated, undoEntry: null}.",
    "workloadForecast":
        "{startDate: 'YYYY-MM-DD' (today, rollover-aware), days, review: [int per day], "
        "learning: [int per day], overdue: {review, learning}, total} — day 0 is today; suspended, "
        "buried and new cards are not counted.",
    # --- test bench (rev 24) ---
    "guiScreenshot": "{path: str, width: int, height: int, target: 'main'|'active'|'window', windowTitle: str, overlays: [title or class name of each window painted on top], data?: base64 PNG (only with returnBase64=true)}",
    "guiWindows": "{windows: [{title, className, objectName, modal: bool, active: bool, isMain: bool, geometry: [x, y, width, height]}] (at most 50), total: int, truncated: bool, mainState: str, activeModal: str|null}",
    "guiWebEval": "{ok: true, value: any JSON, note?: str (value was not JSON-serializable; String(value) returned), truncated?: true + totalChars + preview (value over 200000 chars)} | {ok: false, error: str, stack: str} (the JS threw or the page gave no result) — plus target, windowTitle, elapsedMs on both",
    "guiMenuAction": "{path: str (canonical labels), triggered: true, checkable: bool, checked: bool|null}",
    "guiDialogAction": "{window: str, pressed: str} | {window: str, closed: true}",
    "addonList": "{addons: [{folder, name, ankiwebId: int|null, enabled: bool, compatible: bool, loaded: bool, modifiedMs: int, hasConfig: bool, version: str|null}], total: int}",
    "addonErrors": "{errors: [{ts: int, addon: str|null, type: str, message: str (<=500 chars), traceback: str (last 4000 chars), source: 'excepthook'|'thread'}] (newest first, <= limit), total: int, truncated: bool, failedToLoad: [{folder, name}], capturing: bool (false = another add-on replaced the hook)}",
    "addonConfig": "{folder, config: object|null, hasConfig: bool, redacted: [dotted key paths masked]} (read) | {folder, config (after), changed: [{key, before, after, new: bool}], restartRecommended: bool, appliedLive: bool, liveUpdateError?: str} (set) — dryRun=true: {folder, config, changed, restartRecommended, dryRun: true}",
    "addonSetEnabled": "{folder, enabled: bool, changed: bool, restartRequired: bool} — dryRun=true: {folder, dryRun: true, wouldChange: bool, enabled: bool}",
    "agentLog": "{entries: [{ts: int, action: str, paramKeys: [str], counts: {key: int}, undoEntry?: str}] (newest first, <= limit), total: int, truncated: bool, enabled: bool, file: str}",
}


# actionDocs 'preserves' (SPEC 31.1, revision 18 — round-5 field feedback: "a
# default that changes state is a decision the API made on the caller's
# behalf"; the flip side is that a caller must be able to see what a write
# will NOT touch). One entry per SIDE-EFFECTFUL action: what it preserves
# among scheduling (due/interval/queue), suspension, flags, tags, note ids,
# GUIDs, deck assignment — and, named explicitly, what it does not. Every
# claim is verified against the actual code path or probed on 25.09.4 (an
# untrue 'preserves' claim is worse than none; the probes live in
# tests/headless_round5_test.py). Read-only actions carry NO entry and
# plusInfo omits the key for them — their summaries already say read-only.
_ANKIHUB_SUGGEST_PRESERVES = (
    "Local scheduling, suspension, flags, tags, note ids, GUIDs, deck assignment — the "
    "suggestion is submitted to AnkiHub's server for review, not written into the local "
    "collection. CAVEAT (SPEC 19, inherited from the AnkiHub add-on, not added here): "
    "newly-added media referenced by the note is content-hash RENAMED across the whole "
    "collection (raw SQL, not undoable) and the referencing note FIELDS are rewritten to "
    "match, before the background S3 upload.")
_FIRST_AID_READ_PRESERVES = (
    "The entire collection (firstAidFind only READS its tag list, once per PDF, for "
    "AnKing's topic order), the config, and the PDF itself — only read, on this computer, "
    "never copied, changed, uploaded or sent; nothing touches the network. The one write: "
    "when the chosen PDF is not indexed yet, the call starts indexing it on a background "
    "thread, which saves the page-text index first_aid_index.json in the add-on's "
    "user_files folder (never the repo, never the collection).")
PLUS_ACTION_PRESERVES = {
    "bulkAddNotes":
        "Every PRE-EXISTING note and card: scheduling, suspension, flags, tags, note ids, "
        "GUIDs, deck assignment all untouched — this call only CREATES (new notes, their new "
        "cards, plus media files embedded via audio/video/picture payloads; media writes are "
        "not undoable). Decks and notetypes are never auto-created. Suspension applies only "
        "to the cards this call itself created, and only when the resolved suspend flag is on.",
    "bulkUpdateNoteFields":
        "Scheduling (due/interval/queue) and suspension of every existing card — that half "
        "post-checked per call as suspensionPreserved/schedulingPreserved (SPEC 31.2) — plus "
        "flags and deck assignment (verified by probe, not per-call), note ids and GUIDs; "
        "tags too, unless the entry itself carries "
        "'tags'. NOT preserved: the note's CARD SET can grow — a field edit that introduces a "
        "new cloze number generates that card in the note's own deck (probe-verified: existing "
        "cards' rows stay byte-identical), and removing a cloze deletes nothing — the card "
        "goes empty (see getEmptyCards).",
    "bulkAddTags":
        "Everything except the notes' tag lists (existing tags kept, requested ones appended): "
        "fields, scheduling, suspension, flags, deck assignment, note ids, GUIDs, and the card "
        "set (a tags-only update generates no cards; probe-verified).",
    "addImageOcclusionNote":
        "Every pre-existing note, card and media file (a media name collision renames the "
        "INCOMING image, never an existing file). Adds one note, its cards, and one media "
        "file; first use also adds anki's stock Image Occlusion NOTETYPE when the collection "
        "lacks it — an addition, nothing existing is modified. The target deck must already "
        "exist (never auto-created).",
    "updateImageOcclusionNote":
        "The note's id, GUID, deck assignment, its base image and media file (the image cannot "
        "be changed here), and every existing card's scheduling/suspension/flags. Occlusion "
        "ordinals are cloze numbers, so editing occlusions edits the card set the cloze way: a "
        "NEW ordinal generates its card, a removed one leaves its card EMPTY, never deleted "
        "(see getEmptyCards).",
    "cropImage":
        "The ORIGINAL media file — the crop always lands in a NEW file. Notes not passed in "
        "noteIds entirely; on the passed notes only fields REFERENCING the filename are "
        "rewritten (boundary-guarded match), so scheduling, suspension, flags, tags, note ids, "
        "GUIDs, deck assignment and the card set are all preserved (a filename swap introduces "
        "no cloze numbers).",
    "cropImageOcclusionImage":
        "The original media file (the cropped image is a NEW file), the note's id, GUID, tags "
        "and deck assignment, and every card's scheduling/suspension/flags — kept occlusions "
        "keep their ORDINALS, so cards keep their identity. NOT preserved: the Image field now "
        "references the new file and occlusion geometry is remapped into the cropped frame; a "
        "DROPPED occlusion's card is left EMPTY, never deleted (see getEmptyCards).",
    "storeMediaFilesBulk":
        "The entire collection database — no notes, cards, decks, tags or scheduling — and "
        "every EXISTING media file: a name collision with different bytes renames the INCOMING "
        "file (content-hash suffix), identical bytes dedup to the existing name; the per-item "
        "{requested, actual} pairs disclose which happened.",
    "bulkSuspend":
        "Due dates, intervals, ease, flags, tags, fields, note ids, and deck assignment — "
        "including filtered-deck residency: suspending a card sitting in a filtered deck "
        "leaves it there (probe-verified; only queue changes). NOT preserved: bury state — "
        "suspending a buried card replaces its burial with suspension, and unsuspend returns "
        "EVERY negative queue (buried included) to normal (SPEC 16.1, Deviation #8).",
    "bulkSetDueDate":
        "Flags, fields, tags, note ids, GUIDs, ease factor. NOT preserved — rescheduling is "
        "the job: due/queue/type change on every targeted card ('!' also rewrites the "
        "interval; new cards become review cards), suspension and burial are cleared by "
        "anki's own op (suspension put back under preserveSuspended, burial never), AND "
        "filtered-deck residency: a card sitting in a filtered deck is sent back to its home "
        "deck, odid consumed (probe-verified on 25.09.4).",
    "bulkReplaceInFields":
        "Everything except the ONE named field's HTML on the matched notes: tags ALWAYS, other "
        "fields, existing cards' scheduling/suspension — that half post-checked per call as "
        "suspensionPreserved/schedulingPreserved (SPEC 31.2) — their flags and deck assignment "
        "(verified by probe, not per-call), note ids and GUIDs. "
        "Same card-set caveat as bulkUpdateNoteFields: a replacement that introduces a new "
        "cloze number generates that card; removing one deletes nothing.",
    "renameDeck":
        "Everything about cards and notes: ids, scheduling, suspension, flags, tags, fields. "
        "Cards do not move — deck IDS are stable and only stored deck NAMES change, so 'deck "
        "assignment' is unchanged in the sense that matters; options-preset assignments, "
        "per-deck descriptions and collapse state survive (post-checked as configPreserved).",
    "bulkSetFlag":
        "Scheduling, suspension, deck assignment, fields, tags, note ids — and the NON-user "
        "bits of each card's flags byte: col.set_user_flag_for_cards writes only the flag "
        "bits, where the stock setSpecificValueOfCard workaround clobbers the whole byte. "
        "Only the requested cards' user flag changes.",
    "renameTag":
        "Note fields, ids, GUIDs, every card's scheduling/suspension/flags/deck assignment, "
        "and every OTHER tag on the affected notes — only the matched tag and its '::' "
        "subtree are rewritten.",
    "emptyFilteredDeck":
        "Note content, tags, flags, note ids, intervals, and the cards' HOME deck assignment "
        "— going home IS the operation (anki's own Empty op: did=odid, odid=0, scheduling "
        "intact). NOT preserved: current filtered-deck residency and the filter's temporary "
        "due override — home-deck scheduling is restored.",
    "createFilteredDeck":
        "Note content, tags, flags, note ids, intervals/ease (scheduling travels with the "
        "card: the original due is stashed in odue and restored on empty/rebuild), "
        "suspension and burial (suspended/buried cards are simply never gathered — anki's "
        "own gather rule, probe-verified), and every OTHER deck's membership. Gathered "
        "cards MOVE into the new deck (did = filter, odid = home) — that is the operation "
        "— and answers made inside it reschedule per the saved 'reschedule' flag (false = "
        "preview mode: cards return unchanged). NOT preserved: the current-deck selection "
        "— anki's own build op selects the built deck (GUI parity, probe-verified); "
        "missing '::' parents are added as regular decks (an addition, nothing existing "
        "is modified).",
    "rebuildFilteredDeck":
        "The deck itself and its SAVED config (name, search terms, limits, orders, "
        "reschedule flag — a rebuild only re-runs them), the current-deck selection "
        "(probe-verified: rebuild does NOT re-select the deck, unlike a build), and every "
        "card's note content, tags, flags, intervals/ease, suspension and burial "
        "(suspended/buried cards are never gathered; one suspended INSIDE the deck goes "
        "home on the empty half and is not re-gathered). NOT preserved: the deck's card "
        "membership — empty-then-regather is the operation — so cards the saved terms no "
        "longer match go home and newly-matching cards move in.",
    "deleteEmptyCards":
        "The notes themselves — NEVER deleted (post-checked as notesPreserved); an all-empty "
        "note keeps its first card ('protected'). Every non-empty card, and every surviving "
        "card's scheduling/suspension/flags/deck assignment; fields, tags, note ids, GUIDs "
        "untouched. Deletes exactly the reported empty card ids, nothing else.",
    "createBackup":
        "The entire collection — a backup is a READ of it into a new .colpkg in the profile's "
        "backups folder; no note, card, deck, tag or scheduling state changes.",
    "exportDeckApkg":
        "The entire local collection — an export is a READ into a NEW .apkg (existing files "
        "never overwritten; a serial suffix dodges collisions). The fail-closed filtered-deck "
        "check exists because the PACKAGE can silently lose cards, not because the local "
        "collection changes.",
    "syncNow":
        "No per-item guarantee CAN be stated: a normal sync applies whatever the other side "
        "changed, so any note/card/deck/tag may move — that is a sync's job. What IS "
        "guaranteed: never a FULL sync (wholesale upload/download of the collection is "
        "refused, so this action cannot replace local data outright) and never a dialog.",
    "ankihubSuggestNoteUpdate": _ANKIHUB_SUGGEST_PRESERVES,
    "ankihubSuggestNewNote": _ANKIHUB_SUGGEST_PRESERVES,
    "ankihubStageOptionalTagSuggestion":
        "Everything except the staged notes' tag lists — the one optional tag is appended "
        "through the bulkAddTags path, so fields, scheduling, suspension, flags, deck "
        "assignment, note ids, GUIDs and the card set are all untouched (a tags-only update "
        "generates no cards; probe-verified for bulkAddTags). AnkiHub is NOT touched at all: "
        "no server write, no read, not even their dialog — this action makes zero AnkiHub "
        "calls, and submission happens only when the human right-clicks the selection and "
        "presses Submit in AnkiHub's own UI. GUI side effect, disclosed: the Browser opens "
        "(or refocuses) on a 'nid:...' search — its previous search is replaced.",
    "firstAidStatus": _FIRST_AID_READ_PRESERVES,
    "firstAidFind": _FIRST_AID_READ_PRESERVES,
    "firstAidPick":
        "The entire collection (nothing in it is read or changed) and the PDF itself — only "
        "read, on this computer, never copied, changed, uploaded or sent. Writes exactly two "
        "things: config key 'first_aid_pdf' (the chosen path; the user's other SAVED keys are "
        "written back as they were and nothing else is added, so plusInfo's effectiveConfig "
        "sources do not change) and, once indexing finishes, the page-text index "
        "first_aid_index.json in the add-on's user_files folder. Cancelling writes nothing. "
        "GUI side effect, disclosed: a modal file dialog over Anki until the human chooses "
        "or cancels.",
    "restartAnki":
        "The collection: this action reads and writes none of it. Anki's own quit path saves "
        "it exactly as when you quit by hand (with any backup that is due). syncOnClose=false "
        "skips only the close-time AnkiWeb sync; nothing is lost, the reopened profile syncs "
        "on open when auto sync is on. NOT preserved, by design: every open Anki window "
        "closes (Browser, Add, editors, a review in progress returns to the deck list), and "
        "every add-on starts fresh, running its startup work again — including AnkiHub's own "
        "sync on startup, if enabled, which can replace local-only edits to AnkiHub-managed "
        "notes. An Add window holding unsaved input makes Anki ask the human first; cancelling "
        "keeps Anki open and nothing reopens.",
    # --- test bench (rev 24) ---
    "guiScreenshot": "Read-only for the collection, the add-ons and every window (grab() paints a copy). Writes one PNG: the given path (overwritten if present) or a new file in user_files/screenshots/, where only the newest 50 are kept.",
    "guiWindows": "Read-only: nothing in the collection, the add-ons or the windows changes.",
    "guiWebEval": "Whatever the JS does is not controlled: it runs with the page's full power (it can click, pycmd() into Anki, change the collection through bridge commands). The call itself writes nothing else.",
    "guiMenuAction": "Whatever the menu item does (exactly a human's click). The call itself writes nothing else.",
    "guiDialogAction": "Whatever the button does (exactly a human's click); close is the window's own close (Escape/the close box). Never touches the main window.",
    "addonList": "Read-only: no add-on, config or file changes.",
    "addonErrors": "Read-only, except clear=true empties the in-memory buffer. The hooks it reads always chain to Anki's own handler.",
    "addonConfig": "Without 'set': read-only. With 'set': only the user's saved config (meta.json 'config') of that one add-on - the user's other saved keys are kept as they were and shipped defaults are not copied in. The collection and other add-ons are untouched. dryRun writes nothing.",
    "addonSetEnabled": "Only that add-on's enabled flag in its meta.json; the running session is unchanged until Anki restarts. Never Agent Connect itself. dryRun writes nothing.",
    "agentLog": "Read-only.",
    # --- doctor (rev 24) ---
    "findDuplicateNotes":
        "Read-only unless tagDuplicates=true; then only the duplicate notes' tag lists change "
        "(one tag appended, already-tagged notes untouched): fields, scheduling, suspension, "
        "flags, deck assignment, note ids, GUIDs and the card set are untouched.",
    "checkDatabase":
        "Nothing Anki's check does not touch: it is Anki's own Check Database, which repairs "
        "what it finds (deletes cards with no note or no template, fixes field counts, recreates "
        "missing decks/note types, regenerates missing cards) and may mark the schema changed "
        "(next sync is FULL). NOT preserved: the undo stack is cleared. A backup is taken first "
        "and is the way back.",
    "checkMedia":
        "Note content, scheduling, suspension, flags, tags, deck assignment, note ids, GUIDs — "
        "EXCEPT that Anki's check renames media files with invalid names and rewrites the "
        "referencing notes' fields to match, and extracts pasted data: images into new media "
        "files, rewriting those fields too (all counted in notesModified). NOT preserved: "
        "the undo stack is cleared and the collection's modified time moves. No file is deleted "
        "or trashed.",
    "trashUnusedMedia":
        "The entire collection (no note, card, deck or tag changes) and every referenced media "
        "file — referenced names are refused. Files move to the media trash, not deleted; the "
        "next media sync removes them from AnkiWeb like Check Media's Delete Unused does. Not on "
        "the undo stack: restoreTrashedMedia is the way back.",
    "restoreTrashedMedia":
        "The entire collection and every file already in the media folder (a name clash restores "
        "the trashed copy under a new hashed name instead of overwriting). Not on the undo "
        "stack.",
    # --- tuning (rev 24) ---
    "updateDeckPreset":
        "Every other preset, every deck's preset assignment and its own limits, and the "
        "collection-level options (FSRS on/off, limits behaviour) — passed back unchanged to "
        "the Save op and post-checked in tests. Notes, tags, flags and suspension untouched. "
        "Card rows too, except FSRS memory states (probe-verified; Anki's own Save does the "
        "same, inside the same undo entry): with FSRS on, changing fsrsParams or "
        "desiredRetention rewrites the stored memory state (stability, difficulty, desired "
        "retention) of the preset's cards; with FSRS off, changing fsrsParams clears any "
        "stored memory states (those cards' mod moves). Due dates are never rescheduled "
        "(fsrsReschedule is always off); sort and gather orders only affect future queues.",
    "assignDeckPreset":
        "Every preset's settings, every other deck's assignment and all limits, the "
        "collection-level options; notes, tags, flags, suspension. Like Anki's Save, NOT "
        "preserved (probe-verified): when the new preset's new-card INSERTION order (due vs "
        "random, set in Anki's options) differs, the moved decks' new cards are re-positioned; "
        "with FSRS on, their memory states follow the new preset (no due-date rescheduling).",
    "createDeckPreset":
        "Everything except the new preset row: no deck is assigned to it, no other preset "
        "or deck changes (post-checked in tests).",
    "fsrsOptimize":
        "With apply=false (default) or dryRun=true: everything — the optimizer and the "
        "evaluation only read review history. With apply=true: only the applied presets' "
        "FSRS params change (other settings, other presets, decks, notes untouched); with "
        "FSRS on, Anki recomputes memory states for those presets' cards in the same undo "
        "entry, never their due dates.",
    "fsrsSimulate":
        "Scheduling, due dates, queues, card mod/usn, notes, presets, the undo stack. NOT "
        "preserved (probe-verified; Anki's own simulator in the options screen does the "
        "same): the simulator stores the FSRS memory states it computes (stability, "
        "difficulty) in the data of the preset's reviewed cards, recomputed with the "
        "simulated params; no undo entry, no mod/usn bump, so it does not sync. With FSRS "
        "off nothing reads those states.",
    "changeNoteType":
        "Note ids, GUIDs, tags, and the scheduling, flags, suspension and deck of every card "
        "that survives (a kept card may move to a new template ordinal). NOT preserved: the "
        "content of unmapped fields, cards of removed templates (deleted with their "
        "scheduling; their revlog rows stay in the database), and the collection schema "
        "mark — the next sync is a full sync unless the change is undone first.",
}

DOCS_UPSTREAM = "https://git.sr.ht/~foosoft/anki-connect"
DOCS_UPSTREAM_SOURCE = "https://git.sr.ht/~foosoft/anki-connect"
DOCS_PLUS = "https://github.com/mattccorrell-svg/anki-connect-plus#readme"

#
# Stable error codes (SPEC 25). Every error RAISED by an Agent Connect action carries a
# machine-parseable '[code] ' prefix before the unchanged message body; the
# code is one of this closed vocabulary. Per-item error strings embedded in
# results (skipped[].reason, thumbnails[].error, stored[].error, ...) are NOT
# prefixed — they never raise. Value = retryable: True means the same call
# may succeed later without the caller changing anything.
#
PLUS_ERROR_CODES = {
    'not_found': False,               # note/card/media file/IO notetype/output dir absent
    'invalid_param': False,           # request shape/type/range wrong (house 'invalid parameter:' family)
    'deck_not_found': False,          # named deck does not exist (decks are never auto-created)
    'duplicate': False,              # renameDeck newName (or an implied descendant name) / createFilteredDeck name already taken by another deck; note-level duplicates remain per-item skip reasons
    'cards_in_filtered_decks': False,  # exportDeckApkg fail-closed default: in-scope-home cards sit in filtered decks, or in-scope nested filters hold foreign-homed cards; empty them (emptyFilteredDeck) or pass allowFilteredOmission=true
    'unsupported_format': False,      # image failed to load/encode (corrupt or unsupported format)
    'io_error': False,                # reserved: disk read/write failure (today only per-item errors)
    'batch_reverted': False,          # atomic batch hit a hard error and was rolled back; JSON report after the prefix
    'collection_unavailable': True,   # no collection open (profile screen); retry once a profile is open
    'sync_in_progress': True,         # REACHABLE (rev 13): the plus_api sync guard; poll syncStatus and retry
    'not_logged_in': False,           # a login this add-on cannot perform is required (e.g. AnkiHub add-on logged out)
    'auth_failed': False,             # stored credential rejected by the server (e.g. AnkiHub 401)
    'offline': True,                  # reserved: sync network failures surface in job.error / required, not raises
    'full_sync_required': False,      # reserved: surfaced via the sync job error, never raised
    'network_error': True,            # transport failure / unexpected HTTP status (5xx included)
    'rate_limited': True,             # server rate limit (e.g. AnkiHub 429); wait, then retry
    'permission_denied': False,       # server refused (e.g. AnkiHub 403)
    'validation_error': False,        # well-formed request refused on semantic grounds (wrong note kind, empty crop, server 400)
    'incompatible_ankihub_addon': False,  # AnkiHub add-on missing/disabled/unloaded or drifted from the tested version
    'source_required': False,         # AnkiHub suggestion needs a source object/text it did not get
    'rationale_invalid': False,       # AnkiHub rationale empty or over the dialog's 1023-char cap
    'internal': False,                # unexpected failure inside the add-on or Anki (bug, not a caller error)
    # dispatcher-level, not raised by any action: the requested action name is
    # not served by this server at all (SPEC 25.2, revision 13)
    'unknown_action': False,
    # --- test bench (rev 24) ---
    'dev_tools_disabled': False,      # a devTools action while config key devTools is false
    'timeout': True,                  # guiWebEval: the page did not answer within timeoutMs
}

# plusInfo 'errorCodes' (SPEC 25.1, revision 13 — round-3 field feedback ASK 1
# and ASK 4). retryable is read from PLUS_ERROR_CODES so the two can never
# drift; this map adds the two things a client could not otherwise learn
# without the repo: whether a code is REACHABLE at all today, and what it
# actually means. 'reachable': False marks a code the vocabulary reserves but
# no code path raises — a caller must not build retry logic around it.
PLUS_ERROR_CODE_DOCS = {
    'not_found': {'reachable': True, 'meaning':
        'A named thing does not exist: note, card, media file, IO notetype, output directory, '
        'or an AnkiHub note that is not on AnkiHub / was deleted there; or the First Aid PDF '
        '(firstAidPage: none chosen yet, or the chosen file is not there any more — call '
        'firstAidPick).'},
    'invalid_param': {'reachable': True, 'meaning':
        'The request shape is wrong: the house "invalid parameter: <name>: <why>" family, plus '
        'argument-binding failures (missing required argument, unexpected keyword argument).'},
    'deck_not_found': {'reachable': True, 'meaning':
        'The named deck does not exist. Decks are never auto-created by this add-on.'},
    'duplicate': {'reachable': True, 'meaning':
        'A name you asked to claim is already taken. renameDeck: newName (or an implied '
        'descendant name) resolves to ANY deck other than the very deck being renamed onto '
        'it — the renamed subtree\'s own members included (a case-only respelling resolves '
        'to itself and stays legal). createFilteredDeck: the requested deck name already '
        'exists, matched the way anki matches deck names (case-insensitively, surrounding '
        'whitespace ignored). Both refuse instead of inheriting the backend\'s silent '
        'auto-rename to \'name+\'. Reachable since revision 17. NOTE-level duplicates are '
        'still reported per item in skipped[].reason, never raised.'},
    'cards_in_filtered_decks': {'reachable': True, 'meaning':
        'exportDeckApkg refused (fail-closed default, revision 17): at least one card whose '
        'HOME deck is inside the export scope currently sits in a filtered deck, or a '
        'filtered deck nested inside the scope holds cards homed outside it. The .apkg '
        'would silently omit whole notes, ship scheduling-reset cards, or ship foreign '
        'notes into a recreated regular deck. The message names the filtered decks and '
        'counts. Empty them (emptyFilteredDeck) and re-export, or pass '
        "allowFilteredOmission=true to export anyway with the damage itemized in "
        "'warnings'."},
    'unsupported_format': {'reachable': True, 'meaning':
        'An image could not be loaded or re-encoded (corrupt file, or a format this Qt build '
        'cannot write); or firstAidPage cannot draw the First Aid PDF: this Anki has no PDF '
        'reader (PyQt6.QtPdf), or the PDF is password-protected or not readable as a PDF.'},
    'io_error': {'reachable': False, 'meaning':
        'RESERVED — never raised. Disk read/write failures surface per item in stored[].error.'},
    'batch_reverted': {'reachable': True, 'meaning':
        'An atomic batch hit a hard error and was rolled back completely; a JSON report follows '
        'the message prefix. Nothing was written.'},
    'collection_unavailable': {'reachable': True, 'meaning':
        'No collection is open (Anki is on the profile screen); or, for firstAidPick and '
        'restartAnki, Anki\'s main window is not up yet, so there is nowhere to show the file '
        'dialog / nothing to close yet. RETRYABLE: the identical call succeeds once a profile '
        'is open.'},
    'sync_in_progress': {'reachable': True, 'meaning':
        'A syncNow job is mid-flight and the backend holds the collection lock, so this action '
        'was refused rather than blocking Anki. RETRYABLE: poll syncStatus until job.state '
        'leaves "syncing", then repeat the call. syncStatus, syncNow, plusInfo and ankihubStatus '
        'are never refused this way — they are how you observe and drive the sync.'},
    'not_logged_in': {'reachable': True, 'meaning':
        'A login this add-on cannot perform is required — today only the AnkiHub add-on being '
        'logged out. Requires the AnkiHub add-on to be installed to reach.'},
    'auth_failed': {'reachable': True, 'meaning':
        'A stored credential was rejected BY THE SERVER (AnkiHub HTTP 401). Distinct from '
        'not_logged_in, which is a local check. Requires the AnkiHub add-on to reach.'},
    'offline': {'reachable': False, 'meaning':
        'RESERVED — never raised. Sync network failures surface in syncStatus job.error.code and '
        "in 'required', not as an exception."},
    'full_sync_required': {'reachable': False, 'meaning':
        'RESERVED — never raised. Surfaced via the sync job error and syncStatus.required.'},
    'network_error': {'reachable': True, 'meaning':
        'Transport failure or an unexpected HTTP status (5xx included) talking to AnkiHub. '
        'RETRYABLE. Requires the AnkiHub add-on to reach.'},
    'rate_limited': {'reachable': True, 'meaning':
        'The server applied a rate limit (AnkiHub HTTP 429). RETRYABLE after a wait. Requires '
        'the AnkiHub add-on to reach.'},
    'permission_denied': {'reachable': True, 'meaning':
        'The server refused the operation (AnkiHub HTTP 403). Requires the AnkiHub add-on.'},
    'validation_error': {'reachable': True, 'meaning':
        'A well-formed request refused on semantic grounds: wrong note kind, IO note without an '
        'image, a crop that would drop every occlusion, a deck action aimed at the wrong deck '
        'kind (emptyFilteredDeck/rebuildFilteredDeck on a regular deck; createFilteredDeck '
        'under a filtered parent, or matching zero gatherable cards — nothing is created), '
        'AnkiHub HTTP 400, note already on AnkiHub, firstAidPick while its file dialog is '
        'already open (answer that dialog first), and restartAnki off macOS (quit and reopen '
        'Anki by hand there). Revision 24 (SPEC 38): assignDeckPreset on a filtered deck, an '
        'ambiguous preset name, and changeNoteType refusals — notes spanning several note '
        'types, an AnkiHub-managed note type without allowAnkiHubNotes=true, and a real run '
        'without acceptFullSync=true (a schema change makes the next sync a full sync).'},
    'incompatible_ankihub_addon': {'reachable': True, 'meaning':
        'The AnkiHub add-on is missing, disabled, was not loaded this session, or has drifted '
        'from the version this bridge was tested against. The bridge is unusable either way.'},
    'source_required': {'reachable': True, 'meaning':
        'An AnkiHub suggestion needs a source object/text it did not get (SPEC 19 source rules).'},
    'rationale_invalid': {'reachable': True, 'meaning':
        "An AnkiHub rationale was empty or exceeded the dialog's 1023-character cap."},
    'internal': {'reachable': True, 'meaning':
        'Something unexpected escaped an action (a backend exception or an add-on bug). The '
        'original message body is preserved after the prefix. Not a caller error — report it.'},
    'unknown_action': {'reachable': True, 'meaning':
        'No action by that name is served here. Raised by the DISPATCHER, not by an action; see '
        'the prefixing boundary note. Check plusInfo.actions and upstream AnkiConnect docs.'},
    # --- test bench (rev 24) ---
    'dev_tools_disabled': {'reachable': True, 'meaning':
        'guiWebEval, guiMenuAction, guiDialogAction, addonConfig with set, or addonSetEnabled '
        "while config key devTools is false (its shipped value). Only the human can flip it, in "
        "Tools > Add-ons > Agent Connect > Config; set apiKey too, since devTools lets anything "
        'that reaches the port drive Anki.'},
    'timeout': {'reachable': True, 'meaning':
        'guiWebEval: the page did not answer (or its Promise did not settle) within timeoutMs. '
        'RETRYABLE: a busy or still-loading page may answer next time.'},
}

# The one boundary rule a client cannot infer from a single response (SPEC 25,
# revision 13): the '[code] ' prefix is NOT universal across this server.
PLUS_ERROR_PREFIX_NOTE = (
    "Prefixing boundary: errors from the 70 Agent Connect actions AND the dispatcher's unknown-action "
    "error carry a '[code] ' prefix and populate the response's errorCode/retryable fields. "
    "EVERY OTHER error is passed through verbatim and UNPREFIXED, with errorCode: null and "
    "retryable: null — that is the ~90 UPSTREAM AnkiConnect actions, the dispatcher's api-key "
    "refusal ('valid api key must be provided', the first error a misconfigured client hits: "
    "raised by the dispatcher but deliberately uncoded, since it is not an unknown action and "
    "predates this contract), and malformed-request/JSON-schema validation failures. So "
    "error.split('] ', 1)[0].lstrip('[') is only safe when errorCode is non-null, and "
    "errorCode: null does NOT prove the failure came from an upstream action. Read errorCode; "
    "do not parse the string. Per-item error strings embedded inside a successful result "
    "(skipped[].reason, thumbnails[].error, stored[].error, cards[].error) are never prefixed "
    "and never carry these fields."
)

# Message body for the SPEC 25.2 sync guard (the prefix is added by PlusError).
# Kept here so the vocabulary and its one genuinely reachable retryable raise
# site live together; the guard itself is in plus.py, where the job state is.
SYNC_IN_PROGRESS_MESSAGE = (
    'a sync is in progress and holds the collection lock; poll syncStatus '
    'until job.state leaves "syncing", then retry'
)

# Liveness ceiling for the SPEC 25.2 guard (round-3 review fix). The guard
# refuses 23 actions with the RETRYABLE [sync_in_progress] for as long as the
# job sits in state 'syncing', so 'syncing' must be a state the add-on can
# always leave. _plusSyncDone now guarantees that under try/finally, but that
# only helps if the completion callback runs at all; if taskman never
# delivers it (Anki bug, killed worker), nothing else would ever clear the
# state and the retryable promise would be unsatisfiable until a restart.
# A job still 'syncing' this long after startedMs is therefore REAPED into a
# terminal job error (code 'error' — the §18 job-error vocabulary is
# unchanged) by syncStatus/syncNow/the guard alike, so the documented
# recovery loop (poll syncStatus until state leaves 'syncing') always
# terminates. Deliberately generous: a real sync that is still running when
# the ceiling passes goes back to pre-guard behavior (the next guarded action
# blocks on the collection mutex) — bad, but recoverable, unlike a permanent
# refusal.
SYNC_JOB_STALE_MS = 60 * 60 * 1000  # 1 hour

# AnkiHub HTTP taxonomy code (SPEC 19; kept verbatim in message bodies) ->
# SPEC 25 machine code for the '[code] ' prefix. Note the 401 mapping:
# 'ANKIHUB_NOT_LOGGED_IN' from a server 401 means the STORED token was
# rejected -> auth_failed; the local is_logged_in() check -> not_logged_in.
ANKIHUB_CODE_TO_PLUS_CODE = {
    'VALIDATION_ERROR': 'validation_error',
    'ANKIHUB_NOT_LOGGED_IN': 'auth_failed',
    'PERMISSION_DENIED': 'permission_denied',
    'NOTE_DELETED_ON_ANKIHUB': 'not_found',
    'RATE_LIMITED': 'rate_limited',
    'NETWORK_ERROR': 'network_error',
}


class PlusError(Exception):
    """Action error carrying a stable machine-parseable code (SPEC 25).

    str() renders '[code] message' — the message body is byte-identical to
    the pre-SPEC-25 error text; only the bracketed prefix is new. Callers
    recover the code with error.split('] ', 1)[0].lstrip('[').
    """

    def __init__(self, code, message):
        if code not in PLUS_ERROR_CODES:
            # a typo'd code is a bug in this add-on, never a caller error
            raise ValueError('unknown plus error code: {}'.format(code))
        super().__init__('[{}] {}'.format(code, message))
        self.code = code
        self.message = message
        self.retryable = PLUS_ERROR_CODES[code]


# plusInfo 'recipes' (SPEC 4.9, revision 10): named call patterns callers
# repeatedly failed to discover from per-action docs alone. Static — plusInfo
# must keep working before a profile is open.
PLUS_RECIPES = [
    {
        'name': 'raw field projection',
        'description': ("Raw-fidelity field projection: to read a field's EXACT stored HTML "
                        "(no stripping, no truncation) for chosen fields, call notesSlim with "
                        "fields=[...] + stripHtml=false + maxFieldLength=0. This is the "
                        "read-before-edit primitive: what it returns is byte-identical to what "
                        "bulkUpdateNoteFields/bulkReplaceInFields will operate on."),
        'example': {'action': 'notesSlim',
                    'params': {'query': 'deck:current', 'fields': ['Text'],
                               'stripHtml': False, 'maxFieldLength': 0}},
    },
    {
        'name': 'verified-sync contract',
        'description': ("The collection is verified synced iff syncStatus reports "
                        "job.state == 'done' AND required == 'no_changes' AND "
                        "mediaSyncing == false. Anything less (job error, required "
                        "normal_sync/null, media still running) means NOT verified. "
                        "Start a sync with syncNow, then poll syncStatus until the "
                        "contract holds."),
        'example': {'action': 'syncStatus', 'params': {'timeoutSecs': 8}},
    },
    {
        'name': 'dry-run-then-write pattern',
        'description': ("Preview every bulk write before committing: call the bulk action "
                        "with dryRun=true (bulkUpdateNoteFields also takes diff=true for a "
                        "per-field before/after preview; bulkReplaceInFields previews on every "
                        "dry run), inspect wouldAdd/wouldUpdate/wouldChange + skipped, then "
                        "repeat the identical call with dryRun=false. Dry and real runs share "
                        "the same validation code by construction, so the real run's writes "
                        "match the dry prediction — with one caveat: a bulkUpdateNoteFields "
                        "batch that repeats the same note id may predict MORE updates (and "
                        "duplicate preview entries) than the real sequential run performs, "
                        "because the dry pass compares every entry against stored pre-batch "
                        "values while the real run re-reads the note after each write; the "
                        "final note state still matches the last entry. De-duplicate ids per "
                        "batch for exact parity."),
        'example': {'action': 'bulkUpdateNoteFields',
                    'params': {'notes': [{'id': 1712345678901,
                                          'fields': {'Front': 'new value'}}],
                               'dryRun': True, 'diff': True}},
    },
    {
        'name': 'undo-label convention',
        'description': ("Pass undoLabel on any write action to name its undo entry "
                        "'Agent Connect: <label>' (whitespace collapsed, 80-char cap) so "
                        "multiple batches stay distinguishable in Anki's Undo menu; the "
                        "response's undoEntry always reports the ACTUAL final entry name "
                        "(null when nothing undoable was written)."),
        'example': {'action': 'bulkAddTags',
                    'params': {'noteIds': [1712345678901], 'tags': 'reviewed',
                               'undoLabel': 'PI 7 tag sweep'}},
    },
    {
        'name': 'suspended-draft workflow',
        'description': ("This fork ships one DELIBERATE deviation from Anki's own "
                        "behavior plus one opt-in mode, both switchable (SPEC 27). (1) bulkAddNotes can leave the "
                        "cards it creates SUSPENDED — opt in via param 'suspend' or config "
                        "'suspendNewCards' (ships false) — and lists them in 'suspended', "
                        "so a generated batch lands as a draft: write suspended -> a human "
                        "reads them in the browser -> that human unsuspends. (2) "
                        "bulkSetDueDate PUTS BACK the suspensions anki's set_due_date "
                        "silently clears (param 'preserveSuspended', config "
                        "'preserveSuspendedOnReschedule', default true), reporting both "
                        "'unsuspended' (what anki revived mid-call) and 'resuspended' "
                        "(what this add-on put back) — subtract the second from the first "
                        "for the cards actually left in review. Both re-suspensions are "
                        "merged into the action's OWN undo entry, so a single Ctrl+Z "
                        "reverts the whole thing; buried cards are deliberately NOT re-"
                        "buried. Set either param explicitly to override the config for "
                        "one call: suspend=false / preserveSuspended=false restore stock "
                        "Anki behavior. Preview either with dryRun=true "
                        "('wouldSuspend' / 'wouldResuspend'), and read plusInfo's "
                        "effectiveConfig first to learn THIS install's resolved values of "
                        "'suspendNewCards' / 'preserveSuspendedOnReschedule' — with the source "
                        "('user_config' vs 'shipped_default') of each — before assuming the "
                        "shipped defaults apply."),
        'example': {'action': 'bulkAddNotes',
                    'params': {'notes': [{'deckName': 'Draft', 'modelName': 'Basic',
                                          'fields': {'Front': 'q', 'Back': 'a'}}],
                               'suspend': True,
                               'undoLabel': 'PI 7 draft batch'}},
    },
    {
        'name': 'lean deck sweep',
        'description': ("Reading a whole deck cheaply: call notesSlim with "
                        "omitEmptyFields=true (empty fields are dropped from every "
                        "note's fields dict) and a fields=[...] projection when you "
                        "know which fields you need. On wide notetypes (AnKing-derived, "
                        "19 fields of which ~4 are populated) omitEmptyFields alone cuts "
                        "the payload roughly in half and the call is FASTER. Pair with "
                        "renderCard cssMode='byNotetype' (or format='text', where CSS is "
                        "omitted by default) when you also need rendered cards — the "
                        "notetype stylesheet would otherwise repeat once per card."),
        'example': {'action': 'notesSlim',
                    'params': {'query': 'deck:current', 'omitEmptyFields': True,
                               'limit': 200}},
    },
    {
        'name': 'reading errors',
        'description': ("Never parse the error string. An error response is "
                        "{result: null, error: '[code] message', errorCode: str|null, "
                        "retryable: bool|null}. Branch on errorCode: null means the error "
                        "came from an UPSTREAM AnkiConnect action and carries no code (the "
                        "'[code] ' prefix is absent too), so treat it as opaque. "
                        "retryable=true means the IDENTICAL call may succeed later with no "
                        "change by you — today that is collection_unavailable (open a "
                        "profile), sync_in_progress (poll syncStatus until job.state leaves "
                        "'syncing'), network_error and rate_limited (wait, then retry). "
                        "Everything else needs a different request. plusInfo.errorCodes is "
                        "the full vocabulary with retryable/reachable/meaning, so a client "
                        "can build its retry table at runtime instead of hardcoding one. "
                        "Inside upstream 'multi' each sub-response is formatted "
                        "INDEPENDENTLY, and only the failing ones carry the four keys: a "
                        "FAILING sub-action gets the full {result, error, errorCode, "
                        "retryable} envelope, while a SUCCEEDING one gets {result, error: "
                        "null} — or, if that sub-action omitted \"version\", the bare "
                        "result with no envelope at all (the handler defaults version to 4). "
                        "So test that the sub-response is a dict and that sub.get('error') is "
                        "non-null BEFORE reading errorCode; never index errorCode "
                        "unconditionally. Check per sub-response, never on the outer reply, "
                        "which reports success even when every sub-action failed. Call this "
                        "example once at startup and build your retry table from the "
                        "errorCodes map it returns."),
        'example': {'action': 'plusInfo', 'params': {}},
    },
    {
        'name': 'safe deck export',
        'description': ("The filtered-deck lifecycle, and why exports care. CREATE: "
                        "createFilteredDeck builds a cram deck from a search as one undoable "
                        "op ({name: 'PI9 cram', searchQuery: 'tag:PI9 is:due'}); dryRun "
                        "first answers 'how big would it be' without creating anything, and "
                        "suspended/buried/other-filter cards are never gathered. REBUILD: "
                        "rebuildFilteredDeck re-runs a deck's saved terms (cards go home, "
                        "then regather — returnedFirst/cardsGathered report both halves). "
                        "REPORT: filteredDeckReport is the census — which filtered decks "
                        "hold whose cards right now. EMPTY: emptyFilteredDeck sends ONE "
                        "deck's cards home. The export tie-in: cards sitting in filtered "
                        "decks are a silent hazard — a deck-scoped .apkg OMITS every note "
                        "whose cards are all in out-of-scope filtered decks, ships the rest "
                        "scheduling-reset (a real class deck nearly went out missing 141 "
                        "cards / 96 notes), and ships FOREIGN notes whenever a filter "
                        "nested inside the export scope holds cards homed outside it — so "
                        "exportDeckApkg FAILS CLOSED with [cards_in_filtered_decks] in both "
                        "situations. The pre-export loop: filteredDeckReport with "
                        "deckName=<export deck> for the home-side exposure (totalCards is "
                        "the count the check trips on; the unscoped report shows nested "
                        "filters holding foreign cards), emptyFilteredDeck per named filter, "
                        "then export clean. Pass allowFilteredOmission=true only when the "
                        "damage is wanted — the response then itemizes it in 'warnings' "
                        "instead of refusing."),
        'example': {'action': 'filteredDeckReport', 'params': {'deckName': 'HA2'}},
    },
    {
        'name': 'staged optional-tag publication',
        'description': ("Publishing an AnkiHub Optional Tag group (tags like "
                        "'AnkiHub_Optional::BSOM::MCQ_03::PI_027') stays HUMAN-SUBMITTED "
                        "by design. The pipeline: pick the note ids -> "
                        "ankihubStageOptionalTagSuggestion with dryRun=true to validate "
                        "(canonical 'AnkiHub_Optional::<TagGroup>::<Tag>' shape, every "
                        "note exists, all on ONE AnkiHub deck, at most 500 notes/call) -> "
                        "the real call applies the tag locally as ONE undoable batch, "
                        "opens the Browser on exactly those notes, and STOPS -> a HUMAN "
                        "right-clicks the selection -> AnkiHub -> 'Suggest Optional "
                        "Tags', reviews, and presses Submit in AnkiHub's own dialog. WHY "
                        "the action stops at the Browser: AnkiHub's Terms of Service "
                        "(effective 2025-01-14) prohibit 'any automated use of our "
                        "resources, including... using scripts to create or post "
                        "content', and even OPENING AnkiHub's dialog from code fires "
                        "AnkiHub network calls (deck-extension fetch, tag-group "
                        "prevalidation) with no human action taken — so this API's "
                        "boundary is everything LOCAL plus the Browser selection, and "
                        "every touch of AnkiHub's code and servers happens on the "
                        "human's own clicks (the menu item, then Submit). Automating "
                        "past that boundary would require WRITTEN permission from "
                        "AnkiHub first (they recruit tagging contributors at "
                        "ahmed@ankihub.net); until that permission exists, no Plus "
                        "action calls AnkiHub's optional-tag endpoints or constructs "
                        "their GUI. Re-running a staging is always safe: already-tagged "
                        "notes are skipped (reported in alreadyTagged) and the Browser "
                        "selection simply reopens."),
        'example': {'action': 'ankihubStageOptionalTagSuggestion',
                    'params': {'tag': 'AnkiHub_Optional::BSOM::MCQ_03::PI_027_Pancreas',
                               'noteIds': [1483845152253, 1489115655836],
                               'dryRun': True}},
    },
    {
        'name': 'empty-cards cleanup',
        'description': ("The audit -> remediate loop for empty cards (cloze rewrites leave "
                        "orphan cards behind; anki only offers the manual Tools > Empty "
                        "Cards dialog): checkDeckIntegrity's clozeCardMismatch DETECTS the "
                        "drift, getEmptyCards turns it into an actionable per-note report "
                        "(which card ids a deletion would remove, which last card it would "
                        "protect), deleteEmptyCards dryRun=true previews the exact ids, and "
                        "the real call deletes them as ONE undoable batch. Deletion follows "
                        "anki's own dialog rule: a note is never deleted and never loses its "
                        "last card — an all-empty note keeps its first card, reported in "
                        "'protected' and post-checked in 'notesPreserved'."),
        'example': {'action': 'deleteEmptyCards', 'params': {'dryRun': True}},
    },
    {
        'name': 'first aid pages',
        'description': ("Pages of the user's OWN First Aid PDF for AnKing cards (SPEC 34): "
                        "firstAidStatus first — problem null and file null means none is "
                        "chosen yet, so call firstAidPick, which opens Anki's own file dialog "
                        "for the HUMAN to choose it (a path is never sent in a request). Poll "
                        "firstAidStatus until ready (the first time, each page's words are "
                        "indexed once, in the background; progress goes 0..1). Then "
                        "firstAidFind with the cards' #FirstAid tags (up to 100) gives each "
                        "tag's {page, label} or null, and firstAidPage {page, tag} draws that "
                        "page as a PNG with the topic's heading highlighted; turn up to 'near' "
                        "pages either side with firstAidPage {page} alone. A problem "
                        "('missing', 'scan', 'password') means choose another file; "
                        "'unavailable' means this Anki can't read PDFs. The PDF never leaves "
                        "the computer."),
        'example': {'action': 'firstAidFind',
                    'params': {'tags': ['#AK_Step1_v12::#FirstAid::14_Renal::04_Pathology::21_Nephroblastoma']}},
    },
    {
        'name': 'restart and wait',
        'description': ("Load add-on changes without a human (revision 23, SPEC 35; macOS). "
                        "Call restartAnki and keep its pid. Then call plusInfo about once a "
                        "second: connection refused while Anki is down is normal. When "
                        "plusInfo answers with instance.pid different from that pid, the "
                        "reopened Anki is up with the new add-on code loaded. Allow up to "
                        "giveUpSecs. If plusInfo keeps answering with the OLD pid, Anki did "
                        "not close: usually an Add window asking whether to discard unsaved "
                        "input. Nothing reopens in that case. Before restarting, finish or sync "
                        "local-only edits to AnkiHub-managed notes: the reopened profile runs "
                        "every add-on's startup work again, AnkiHub's own sync included."),
        'example': {'action': 'restartAnki', 'params': {}},
    },
    # --- test bench (rev 24) ---
    {
        'name': 'add-on test bench',
        'description': ("Build and debug an Anki add-on without risking a real collection "
                        "(SPEC 36): run a SANDBOX Anki (tools/anki_sandbox.py create/start, "
                        "offline, its own base folder and port, devTools on) - never the "
                        "user's own profile. Loop: guiScreenshot (a PNG path; look at it), "
                        "addonErrors (exceptions attributed to add-on folders, plus add-ons "
                        "that failed to import), guiWindows (a dialog in the way?), "
                        "guiWebEval (inspect the reviewer DOM), guiDialogAction (dismiss "
                        "it), then edit the code and 'anki_sandbox.py reload' (stop, "
                        "re-copy, start, print addonErrors). agentLog shows every write "
                        "this API made."),
        'example': {'action': 'addonErrors', 'params': {'limit': 5}},
    },
    # --- doctor (rev 24) ---
    {
        'name': 'collection checkup',
        'description': ("A mechanic's pass over a whole collection (SPEC 37): collectionOverview "
                        "for the shape (sizes, decks, note types, presets), then "
                        "collectionDoctor for findings, worst first. Each finding names its "
                        "fix: an action plus params (in dry-run form where the action has one: "
                        "run it, read the preview, repeat with dryRun=false) or a manualHint for "
                        "a GUI-only step. Fix errors first (databaseIntegrity -> checkDatabase, "
                        "which backs up first; missingMedia -> checkMedia dryRun), then warnings, "
                        "then housekeeping (unusedMedia -> trashUnusedMedia, recoverable with "
                        "restoreTrashedMedia; unusedTags -> clearUnusedTags). Re-run "
                        "collectionDoctor at the end: fixed findings disappear, healthy=true "
                        "means no errors or warnings remain."),
        'example': {'action': 'collectionDoctor', 'params': {'sampleLimit': 10}},
    },
    # --- tuning (rev 24) ---
    {
        'name': 'tune workload',
        'description': ("Answer 'what happens to my workload if I change retention?' "
                        "(SPEC 38). deckPresetReport -> pick the preset and note its "
                        "desiredRetention. fsrsSimulate with a few retentions, e.g. "
                        "[0.85, 0.9, 0.95], then poll fsrsJobStatus until state is done. "
                        "Present the tradeoff in plain numbers: average reviews and "
                        "minutes per day, and memorizedAtEnd, per retention. Only on the "
                        "user's explicit word: updateDeckPreset {set: {desiredRetention}} "
                        "(dryRun=true first shows the diff). Never change a preset "
                        "without that go-ahead."),
        'example': {'action': 'fsrsSimulate',
                    'params': {'presetName': 'Default', 'desiredRetention': [0.85, 0.9, 0.95]}},
    },
]

UNDO_BULK_ADD = 'Agent Connect: Bulk Add'
UNDO_BULK_UPDATE = 'Agent Connect: Bulk Update'
UNDO_BULK_TAGS = 'Agent Connect: Bulk Tags'
UNDO_CROP_IMAGE = 'Agent Connect: Crop Image'
UNDO_CROP_IO = 'Agent Connect: Crop IO Image'
UNDO_BULK_SUSPEND = 'Agent Connect: Bulk Suspend'
UNDO_BULK_DUE = 'Agent Connect: Bulk Due Date'
UNDO_BULK_REPLACE = 'Agent Connect: Replace in Fields'
UNDO_RENAME_DECK = 'Agent Connect: Rename Deck'
UNDO_BULK_FLAG = 'Agent Connect: Bulk Flag'
UNDO_RENAME_TAG = 'Agent Connect: Rename Tag'
UNDO_EMPTY_FILTERED = 'Agent Connect: Empty Filtered Deck'
UNDO_CREATE_FILTERED = 'Agent Connect: Create Filtered Deck'
UNDO_REBUILD_FILTERED = 'Agent Connect: Rebuild Filtered Deck'
UNDO_DELETE_EMPTY = 'Agent Connect: Delete Empty Cards'
UNDO_STAGE_OPTIONAL_TAG = 'Agent Connect: Stage Optional Tag'

# undoLabel (SPEC 24): every write action takes an optional undoLabel whose
# sanitized form becomes the undo entry name 'Agent Connect: <label>', so
# the Undo menu can distinguish same-action batches. sanitize_undo_label().
UNDO_LABEL_PREFIX = 'Agent Connect: '
UNDO_LABEL_MAX_CHARS = 80

# cards.queue: -1 = suspended; any negative queue (-1 suspended, -2 sibling-
# buried, -3 manually buried) is restored by the backend unsuspend op (SPEC 16)
QUEUE_SUSPENDED = -1

#
# Suspension control (SPEC 27, spec revisions 15-16). The two defaults ship
# SPLIT since revision 16 (the pre-publication defaults split):
#   * preserveSuspendedOnReschedule ships True -- the one DELIBERATE DEVIATION
#     from Anki's native behavior that stays on by default: anki's own
#     set_due_date turns every targeted card into a review card, silently
#     RESURRECTING suspended ones (one deck-wide reschedule can revive every
#     leech you ever suspended). With preserve_suspended the cards that were
#     suspended before the call are put back afterwards, inside the SAME undo
#     entry, disclosed in 'resuspended'.
#   * suspendNewCards ships False since revision 16 -- stock-compatible:
#     bulkAddNotes leaves new cards LIVE unless the suspended-draft workflow
#     is opted into per call (suspend=true) or per config.
# See SPEC 27 and README for the full rationale and the switches.
# These constants are the documented fallback used whenever the parameter is
# None AND no usable config value exists; connect_plus/config.json ships the
# same two values under CONFIG_PRESERVE_SUSPENDED / CONFIG_SUSPEND_NEW_CARDS
# and util.DEFAULT_CONFIG mirrors them (all three are locked in lockstep by a
# test). core.py never reads config itself -- it is aqt-free, so plus.py
# resolves the config and passes an explicit bool down. An explicit parameter
# always wins over config; config wins over these constants.
#
DEFAULT_PRESERVE_SUSPENDED_ON_RESCHEDULE = True
DEFAULT_SUSPEND_NEW_CARDS = False
CONFIG_PRESERVE_SUSPENDED = 'preserveSuspendedOnReschedule'
CONFIG_SUSPEND_NEW_CARDS = 'suspendNewCards'

# reserved 'field' name for the tag row of a bulkUpdateNoteFields dry-run diff
# preview (SPEC 4.2, revision 12). Anki does NOT forbid a notetype field
# literally named '__tags__' (probe-verified: models.add accepts it), so the
# collision is possible-but-pathological and is documented rather than
# defended against; a note's field rows are always emitted BEFORE its tag row.
TAGS_PREVIEW_FIELD = '__tags__'

# default target folder for exportDeckApkg when outPath is omitted (SPEC 17)
EXPORT_DEFAULT_DIR = os.path.expanduser('~/Downloads')

IO_STOCK_KIND = 6

# Formats QImageWriter can encode on this Qt build (probe-verified, SPEC 11.3).
# QImage can READ more (gif/svg/svgz/pdf/tga); crops of those re-encode as PNG.
CROP_WRITE_FORMATS = {'bmp', 'cur', 'heic', 'heif', 'icns', 'ico', 'jfif', 'jp2',
                      'jpeg', 'jpg', 'pbm', 'pgm', 'png', 'ppm', 'tif', 'tiff',
                      'wbmp', 'webp', 'xbm', 'xpm'}

# pixel tolerance when deciding whether a remapped occlusion rect was actually
# trimmed by the crop (absorbs float noise from the 4-decimal stored coords)
CLIP_EPS_PX = 1e-6

# SQLite allows at most 32766 bound variables per statement; chunk IN-lists
# well below that so fixed parameters (mid, dids, since/until, limit) still fit.
SQL_IN_CHUNK = 15000

# read-only action caps (SPEC 13, 14): oversized requests are clamped, not rejected
NOTES_SLIM_LIMIT_CAP = 2000
# checkDeckIntegrity's collection-wide orphan array is capped by default
# (SPEC 20, revision 12); the full size always ships as orphanMediaCount
ORPHAN_MEDIA_DEFAULT_LIMIT = 100
THUMBNAIL_DIM_CAP = 1024
THUMBNAIL_FORMATS = {'jpeg', 'png'}

# SyncStatusResponse.Required / SyncCollectionResponse.ChangesRequired proto
# enum -> stable string maps (SPEC 18). Any post-sync required != 0 means a
# normal sync cannot converge, so plus.py refuses with full_sync_required.
SYNC_STATUS_REQUIRED = {0: 'no_changes', 1: 'normal_sync', 2: 'full_sync_required'}
SYNC_COLLECTION_REQUIRED = {0: 'no_changes', 1: 'normal_sync', 2: 'full_sync',
                            3: 'full_download', 4: 'full_upload'}


#
# Shared helpers
#

def io_num(v):
    s = '{:.4f}'.format(float(v))
    if s.startswith('0.'):
        s = s[1:]
    return s


def serialize_occlusions(shapes, hide_all_guess_one=True):
    if not isinstance(shapes, list):
        raise PlusError('invalid_param', 'invalid parameter: occlusions: string or array required')
    if not shapes:
        raise PlusError('invalid_param', 'invalid parameter: occlusions: at least one occlusion required')

    clozes = []
    for i, shape in enumerate(shapes):
        if not isinstance(shape, dict):
            raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: object required'.format(i))
        for key in ('left', 'top', 'width', 'height'):
            value = shape.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: {} must be a number'.format(i, key))
        left, top = shape['left'], shape['top']
        width, height = shape['width'], shape['height']
        if not (0 <= left <= 1) or not (0 <= top <= 1):
            raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: left and top must be within 0-1'.format(i))
        if not (0 < width <= 1) or not (0 < height <= 1):
            raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: width and height must be within 0-1'.format(i))
        # io_num serializes at 4 decimal places; reject sizes that would
        # round to a zero-width/zero-height rect despite passing the range check
        if float('{:.4f}'.format(float(width))) == 0 or float('{:.4f}'.format(float(height))) == 0:
            raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: width and height must be at least 0.00005'.format(i))
        ordinal = shape.get('ordinal', i + 1)
        if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
            raise PlusError('invalid_param', 'invalid parameter: occlusions[{}]: ordinal must be a non-negative integer'.format(i))

        properties = 'left={}:top={}:width={}:height={}'.format(
            io_num(left), io_num(top), io_num(width), io_num(height))
        if hide_all_guess_one:
            properties += ':oi=1'
        clozes.append('{{{{c{}::image-occlusion:rect:{}}}}}'.format(ordinal, properties))

    return '<br>'.join(clozes)


def parse_io_response_occlusions(resp_note):
    entries = []
    for occlusion in resp_note.occlusions:
        for shape in occlusion.shapes:
            properties = {prop.name: prop.value for prop in shape.properties}
            entry = {'ordinal': occlusion.ordinal, 'shape': shape.shape}
            if shape.shape == 'rect':
                try:
                    for key in ('left', 'top', 'width', 'height'):
                        entry[key] = float(properties.pop(key))
                except (KeyError, ValueError):
                    entry = {'ordinal': occlusion.ordinal, 'shape': shape.shape,
                             'properties': {prop.name: prop.value for prop in shape.properties}}
                else:
                    if properties:
                        entry['properties'] = properties
            else:
                entry['properties'] = properties
            entries.append(entry)
    return entries


def find_io_notetype_id(col):
    for notetype in col.models.all():
        if notetype.get('originalStockKind') == IO_STOCK_KIND:
            return notetype['id']
    notetype = col.models.by_name('Image Occlusion')
    if notetype is not None:
        return notetype['id']
    raise PlusError('not_found', 'image occlusion notetype not found')


def sanitize_undo_label(label):
    """None -> None (the action keeps its default undo entry name). A string
    -> 'Agent Connect: <label>' with whitespace runs (newlines included)
    collapsed to single spaces, ends stripped, and the label capped at 80
    characters (SPEC 24). Anything else — or a label that sanitizes to
    nothing — is a parameter error, raised before any write."""
    if label is None:
        return None
    if not isinstance(label, str):
        raise PlusError('invalid_param', 'invalid parameter: undoLabel: string required')
    cleaned = ' '.join(label.split())[:UNDO_LABEL_MAX_CHARS].rstrip()
    if not cleaned:
        raise PlusError('invalid_param', 'invalid parameter: undoLabel: non-empty string required')
    return UNDO_LABEL_PREFIX + cleaned


def _revert_batch(col, undo_name):
    # Reverts the batch's merged undo entry. Also called when zero ops merged
    # into the entry: undoing an empty custom entry is a data no-op but pops
    # it off the stack, so we never leave a do-nothing item in the Undo menu
    # (SPEC Deviation #7).
    #
    # Returns True iff the undo actually fired. Our entry is only ours to pop
    # while it is still on TOP: if an op succeeded but its merge_undo_entries
    # raised, anki's own entry ("Suspend", ...) sits above ours, the name check
    # fails and nothing is reverted. A caller about to TELL the world "batch
    # reverted" must branch on this — a false 'reverted' makes the caller's
    # retry duplicate the writes (SPEC 27.4, revision 15 fix pass).
    if col.undo_status().undo == undo_name:
        col.undo()
        return True
    return False


def _pop_empty_undo(col, target, written, undo_name):
    # Non-atomic path: the lazily created entry stayed empty because every
    # write after its creation failed; drop it so the UI matches undoEntry=null.
    if target is not None and not written:
        _revert_batch(col, undo_name)


def _batch_error(action, undo_name, count_key, index, error, count, skipped):
    report = {'failedIndex': index, 'error': str(error), count_key: count, 'skipped': skipped}
    return PlusError('batch_reverted', '{} failed (batch reverted): {}'.format(
        action, json.dumps(report, separators=(',', ':'))))


def resolve_suspension_flag(value, name, default):
    """Resolve a suspension-control parameter (SPEC 27).

    None -> the documented default (a plus.py wrapper has usually already
    replaced None with the config value, so None here means "nothing said
    anywhere"); a real bool -> itself; anything else is a parameter error
    raised BEFORE any write, so a typo can never half-apply a policy.
    """
    if value is None:
        return default
    if not isinstance(value, bool):
        raise PlusError('invalid_param',
                        'invalid parameter: {}: boolean required'.format(name))
    return value


def _validate_tag_list(tags, name):
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise PlusError('invalid_param', 'invalid parameter: {}: list of strings required'.format(name))


def tag_registry_map(col):
    """{lowercased tag: the spelling the collection has REGISTERED}.

    One col.tags.all() read, hoisted out of per-note loops on purpose: on a
    real AnKing-sized collection the registry is ~10k strings, so calling it
    once per note in a bulk batch would dominate the call.
    """
    registered = {}
    for existing in col.tags.all():
        registered.setdefault(existing.lower(), existing)
    return registered


def canonify_tags(tags, registry):
    """Predict the tag list anki will actually STORE for a requested list.

    Round-3 review fix. `note.tags = list(tags); col.update_note(note)` does
    not store `tags` — the backend canonifies on save, and every step of that
    is observable from the outside. Measured on scratch collections:

        ['beta','alpha']        -> ['alpha','beta']    (sorted)
        ['alpha','alpha']       -> ['alpha']           (de-duplicated)
        ['  alpha  ']           -> ['alpha']           (whitespace stripped)
        ['gamma delta']         -> ['delta','gamma']   (ONE request -> TWO tags)
        ['Beta','beta']         -> ['Beta']            (case-insensitive dedup,
                                                        first occurrence wins)
        ['Zed','apple']         -> ['apple','Zed']     (sort is case-INsensitive)
        ['BETA'] with 'beta'
          already registered    -> ['beta']            (registry spelling wins)

    That last rule is why `registry` (from tag_registry_map) is a parameter:
    the backend matches each tag case-insensitively against the collection's
    registered tag list and stores the REGISTERED spelling. The match is on
    the FULL tag — a registered `Parent::Child` does not lend its case to a
    new `parent::other`, probe-verified. So the prediction is
    collection-dependent and cannot be a pure string function.

    Used for two things that were both wrong before: the `__tags__` dry-run
    preview row's `after` (which promised the raw request, a post-state the
    write would not produce) and the shared no-op comparison (which compared
    the raw request against already-canonical stored tags, so an identical
    repeat of any non-canonical request always re-wrote the note — mod/usn
    bump plus an undo entry for no net change).

    `col.tags.canonify()` is NOT usable: it is a deprecated no-op stub in
    25.09.4 (SP/anki/tags.py:144, verified — it returns its input unchanged)
    and there is no canonify RPC to call instead.

    Two documented approximations, neither of which can cause a wrong write —
    the worst case is a preview row or a no-op suppression that reverts to
    the old (over-reporting) behavior:
      * case folding uses python's str.lower(), the backend uses rust
        unicase. They agree on ASCII and on ordinary accented text (probe:
        'Ärger'/'ärger' de-duplicate identically); exotic pairs such as
        'STRASSE'/'straße' could differ.
      * `registry` is a snapshot. Inside one bulk batch an earlier entry can
        register a tag that a later entry names with different case; the
        later entry is canonified against the pre-batch registry.
    """
    requested = ' '.join(tags).split()
    deduped = {}
    for tag in requested:
        key = tag.lower()
        # first occurrence wins, then the registry spelling overrides it
        deduped.setdefault(key, registry.get(key, tag))
    return sorted(deduped.values(), key=str.lower)


#
# Bulk actions
#

def _preservation_post_check(col, snapshot):
    """(suspensionPreserved, schedulingPreserved) — SPEC 31.2.

    snapshot is {cardId: (queue, due, ivl)} captured immediately before the
    notes carrying those cards were written. Re-read the same cards and
    compare: a VERIFIED fact, not a promise (the renameDeck configPreserved
    pattern). suspensionPreserved covers the suspension facet alone — queue
    -1 membership unchanged in either direction; schedulingPreserved covers
    the whole (queue, due, ivl) triple, so a suspension flip trips both. A
    card that vanished mid-call fails both (a field write must never do
    that). Cards BORN during the call (a new cloze number generating its
    card) are absent from the snapshot by construction: new cards are not
    "moved" state. Both True on an empty snapshot — zero writes moved zero
    cards. Report false HONESTLY: it should never happen, and that is the
    alarm's point.
    """
    suspension_preserved = True
    scheduling_preserved = True
    if not snapshot:
        return suspension_preserved, scheduling_preserved
    after = {}
    ids = sorted(snapshot)
    for start in range(0, len(ids), SQL_IN_CHUNK):
        chunk = ids[start:start + SQL_IN_CHUNK]
        for cid, queue, due, ivl in col.db.all(
                'select id, queue, due, ivl from cards where id in ({})'.format(
                    ','.join(str(int(c)) for c in chunk))):
            after[cid] = (queue, due, ivl)
    for cid, before in snapshot.items():
        now = after.get(cid)
        if now is None:
            suspension_preserved = False
            scheduling_preserved = False
            continue
        if (before[0] == QUEUE_SUSPENDED) != (now[0] == QUEUE_SUSPENDED):
            suspension_preserved = False
        if before != now:
            scheduling_preserved = False
    return suspension_preserved, scheduling_preserved


def bulk_add_notes(col, notes, atomic=True, allow_duplicates=False, dry_run=False,
                   suspend=None, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_ADD
    if not isinstance(notes, list):
        raise PlusError('invalid_param', 'invalid parameter: notes: list required')
    # SPEC 27: suspend the cards this batch creates. Resolved (and type-checked)
    # before the empty-list early return so every return shape below can report
    # the decision, and before any write so a bad value never lands a half-batch.
    suspend_new = resolve_suspension_flag(suspend, 'suspend', DEFAULT_SUSPEND_NEW_CARDS)
    if not notes:
        if dry_run:
            return {'wouldAdd': 0, 'wouldSuspend': suspend_new, 'skipped': [],
                    'undoEntry': None}
        return {'added': [], 'suspended': [], 'skipped': [], 'undoEntry': None}
    for i, note in enumerate(notes):
        if not isinstance(note, dict):
            raise PlusError('invalid_param', 'invalid parameter: notes[{}]: object required'.format(i))

    # resolution pass: no writes
    resolved = []
    for i, note in enumerate(notes):
        modelName = note.get('modelName')
        if modelName is not None and not isinstance(modelName, str):
            resolved.append({'skip': 'invalid parameter: notes[{}].modelName: string required'.format(i)})
            continue
        model = col.models.by_name(modelName) if modelName else None
        if model is None:
            resolved.append({'skip': 'model was not found: {}'.format(modelName)})
            continue
        deckName = note.get('deckName')
        if deckName is not None and not isinstance(deckName, str):
            resolved.append({'skip': 'invalid parameter: notes[{}].deckName: string required'.format(i)})
            continue
        did = col.decks.id_for_name(deckName) if deckName else None
        if did is None:
            resolved.append({'skip': 'deck was not found: {}'.format(deckName)})
            continue

        fields = note.get('fields') or {}
        if not isinstance(fields, dict):
            resolved.append({'skip': 'invalid parameter: notes[{}].fields: object required'.format(i)})
            continue
        fieldNames = {fld['name'] for fld in model['flds']}
        unknown = next((name for name in fields if name not in fieldNames), None)
        if unknown is not None:
            resolved.append({'skip': 'field was not found in model: {}'.format(unknown)})
            continue
        badValue = next((name for name, value in fields.items() if not isinstance(value, str)), None)
        if badValue is not None:
            resolved.append({'skip': 'invalid parameter: notes[{}].fields.{}: string required'.format(i, badValue)})
            continue

        tags = note.get('tags') or []
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            resolved.append({'skip': 'invalid parameter: notes[{}].tags: list of strings required'.format(i)})
            continue

        options = note.get('options') or {}
        allow = options.get('allowDuplicate', allow_duplicates) if isinstance(options, dict) else allow_duplicates
        if not isinstance(allow, bool):
            resolved.append({'skip': 'invalid parameter: notes[{}].options.allowDuplicate: boolean required'.format(i)})
            continue

        firstField = model['flds'][0]['name']
        stripped = anki.utils.strip_html_media(fields.get(firstField, ''))
        if not stripped.strip():
            resolved.append({'skip': 'empty first field'})
            continue

        resolved.append({
            'model': model,
            'did': did,
            'fields': fields,
            'tags': tags,
            'allow': allow,
            'csum': anki.utils.field_checksum(fields.get(firstField, '')),
            'stripped': stripped,
        })

    # duplicate precheck: one read-only select per distinct mid
    csumsByMid = {}
    for entry in resolved:
        if 'skip' not in entry:
            csumsByMid.setdefault(entry['model']['id'], set()).add(entry['csum'])

    existingByMid = {}
    for mid, csums in csumsByMid.items():
        existing = set()
        csumList = sorted(csums)
        for start in range(0, len(csumList), SQL_IN_CHUNK):
            chunk = csumList[start:start + SQL_IN_CHUNK]
            placeholders = ','.join('?' * len(chunk))
            rows = col.db.all(
                'select csum, flds from notes where mid = ? and csum in ({})'.format(placeholders),
                mid, *chunk)
            existing.update(anki.utils.strip_html_media(flds.split('\x1f')[0]) for _, flds in rows)
        existingByMid[mid] = existing

    seen = set()
    for entry in resolved:
        if 'skip' in entry:
            continue
        key = (entry['model']['id'], entry['stripped'])
        if not entry['allow']:
            if entry['stripped'] in existingByMid.get(entry['model']['id'], set()):
                entry['skip'] = 'duplicate'
                continue
            if key in seen:
                entry['skip'] = 'duplicate (within batch)'
                continue
        seen.add(key)

    # dry run: everything above IS the real path's validation (resolution pass
    # + duplicate precheck, both read-only); stop at the zero-write boundary
    # so the two paths cannot drift (SPEC 15)
    if dry_run:
        skipped = [{'index': i, 'reason': entry['skip']}
                   for i, entry in enumerate(resolved) if 'skip' in entry]
        # 'wouldSuspend' is the resolved DECISION, not a count: card ids (and
        # even the card COUNT, for a cloze notetype) do not exist until a real
        # add, so a number here would be a guess (SPEC 15, 27).
        return {'wouldAdd': len(resolved) - len(skipped), 'wouldSuspend': suspend_new,
                'skipped': skipped, 'undoEntry': None}

    # write pass
    added = []
    skipped = []
    target = None
    for i, entry in enumerate(resolved):
        if 'skip' in entry:
            skipped.append({'index': i, 'reason': entry['skip']})
            continue
        try:
            ankiNote = anki.notes.Note(col, entry['model'])
            for name, value in entry['fields'].items():
                ankiNote[name] = value
            ankiNote.tags = list(entry['tags'])
            if target is None:
                target = col.add_custom_undo_entry(undo_name)
            col.add_note(ankiNote, entry['did'])
            col.merge_undo_entries(target)
            added.append(ankiNote.id)
        except Exception as e:
            if atomic:
                _revert_batch(col, undo_name)
                raise _batch_error('bulkAddNotes', undo_name, 'addedBeforeRevert', i, e, len(added), skipped)
            skipped.append({'index': i, 'reason': str(e)})

    # SPEC 27: leave the batch's new cards suspended, INSIDE the same undo
    # entry (one Ctrl+Z must not leave notes added but unsuspended). Cards are
    # collected per note via col.card_ids_of_note (no raw SQL) and suspended in
    # ONE op after the loop; freshly created cards are queue 0, so the op
    # changes every one of them and 'suspended' == the ids passed to it.
    suspended = []
    if suspend_new and added:
        for nid in added:
            suspended.extend(col.card_ids_of_note(nid))
        try:
            suspendOp = col.sched.suspend_cards(suspended)
            col.merge_undo_entries(target)
        except Exception as e:
            # A failure HERE is always fatal, even under atomic=false: the
            # caller asked for suspended drafts, and handing back added-but-
            # live notes while reporting success is exactly the silent
            # divergence this add-on refuses to ship. 'failedStep' replaces
            # 'failedIndex' because the step is not per-note.
            reverted = _revert_batch(col, undo_name)
            if reverted:
                report = {'failedStep': 'suspend', 'error': str(e),
                          'addedBeforeRevert': len(added), 'skipped': skipped}
                raise PlusError('batch_reverted',
                                'bulkAddNotes failed (batch reverted): {}'.format(
                                    json.dumps(report, separators=(',', ':'))))
            # The revert could NOT run (our entry was no longer on top —
            # suspend_cards succeeded and only the merge failed, so anki's own
            # entry is above ours). Say exactly that and name what is still in
            # the collection: claiming 'reverted' here would make a retry
            # create the notes twice (SPEC 4.1/27.4).
            report = {'failedStep': 'suspend', 'error': str(e), 'reverted': False,
                      'addedStillCommitted': len(added), 'addedIds': added,
                      'skipped': skipped}
            raise PlusError('internal',
                            'bulkAddNotes failed (batch NOT reverted): {}'.format(
                                json.dumps(report, separators=(',', ':'))))
        # Honesty cross-check (SPEC 27.4): 'suspended' must be post-op state,
        # not the ids we handed the backend. suspend_cards is the one scheduler
        # op that answers authoritatively (OpChangesWithCount) and every
        # freshly created card is queue 0, so the count MUST equal the ids
        # passed; if it ever does not, re-read the queues and report only the
        # cards that really are suspended rather than over-claiming.
        suspendCount = getattr(suspendOp, 'count', None)
        if suspendCount is not None and suspendCount != len(suspended):
            confirmed = []
            for cid in suspended:
                try:
                    if col.get_card(cid).queue == QUEUE_SUSPENDED:
                        confirmed.append(cid)
                except NotFoundError:  # pragma: no cover - handlers are serialized
                    continue
            suspended = confirmed

    _pop_empty_undo(col, target, added, undo_name)
    return {'added': added, 'suspended': suspended, 'skipped': skipped,
            'undoEntry': undo_name if added else None}


def bulk_update_note_fields(col, notes, atomic=True, dry_run=False, diff=False,
                            max_preview=20, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_UPDATE
    if not isinstance(notes, list):
        raise PlusError('invalid_param', 'invalid parameter: notes: list required')
    if not isinstance(diff, bool):
        raise PlusError('invalid_param', 'invalid parameter: diff: boolean required')
    if isinstance(max_preview, bool) or not isinstance(max_preview, int) or max_preview < 0:
        raise PlusError('invalid_param', 'invalid parameter: maxPreview: int >= 0 required')
    if diff and not dry_run:
        # diff is a preview feature (SPEC 4.2, revision 10); the real run
        # stays lean — reading before-values back would double its cost
        raise PlusError('invalid_param', 'invalid parameter: diff: only valid with dryRun')

    updated = []
    unchanged = []
    skipped = []
    preview = []       # dryRun+diff only: [{noteId, field, before, after}], capped
    diffTotal = 0      # changed-field entries found, INCLUDING those past the cap
    snapshot = {}      # SPEC 31.2: {cardId: (queue, due, ivl)} of notes actually written
    target = None
    tagRegistry = None  # lazy: one col.tags.all() read, only if some entry has tags
    for i, entry in enumerate(notes):
        if not isinstance(entry, dict):
            skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}]: object required'.format(i)})
            continue
        nid = entry.get('id')
        if isinstance(nid, bool) or not isinstance(nid, int):
            skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}]: id required'.format(i)})
            continue
        fields = entry.get('fields')
        tags = entry.get('tags')
        if fields is None and tags is None:
            skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}]: fields or tags required'.format(i)})
            continue
        if fields is not None and not isinstance(fields, dict):
            skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}].fields: object required'.format(i)})
            continue
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}].tags: list of strings required'.format(i)})
            continue

        try:
            ankiNote = col.get_note(nid)
        except NotFoundError:
            skipped.append({'index': i, 'reason': 'note was not found: {}'.format(nid)})
            continue

        # validate the whole entry before mutating the note
        if fields is not None:
            unknown = next((name for name in fields if name not in ankiNote), None)
            if unknown is not None:
                skipped.append({'index': i, 'reason': 'field was not found in note: {}'.format(unknown)})
                continue
            badValue = next((name for name, value in fields.items() if not isinstance(value, str)), None)
            if badValue is not None:
                skipped.append({'index': i, 'reason': 'invalid parameter: notes[{}].fields.{}: string required'.format(i, badValue)})
                continue

        # tags are compared and previewed in the form anki will actually
        # STORE, not as requested (round-3 review fix; see canonify_tags).
        # Comparing the raw request against already-canonical stored tags made
        # an identical repeat of any non-canonical request ('gamma delta',
        # ['b','a'], ['x','X'], ' padded ') report 'updated' and re-write the
        # note every time, for no net data change.
        if tags is not None:
            if tagRegistry is None:
                tagRegistry = tag_registry_map(col)
            canonTags = canonify_tags(tags, tagRegistry)
        else:
            canonTags = None

        # no-op detection (shared rule with bulkAddTags, SPEC 4.2/4.3): an
        # entry whose requested fields AND tags all byte-match the note's
        # current values is never written — it lands in 'unchanged', creates
        # no undo entry, and the check is read-only so the dry and real paths
        # share it by construction (SPEC 15)
        if ((fields is None or all(ankiNote[name] == value for name, value in fields.items()))
                and (canonTags is None or canonTags == ankiNote.tags)):
            unchanged.append(nid)
            continue

        # dry run: full per-entry validation done, nothing read past this point
        # touches the collection or the in-memory Note (SPEC 15)
        if dry_run:
            updated.append(nid)
            if diff:
                # one preview entry PER CHANGED FIELD, unchanged fields
                # omitted (byte comparison against the loaded note — the
                # same read the no-op check above already performs)
                if fields is not None:
                    for name, value in fields.items():
                        if ankiNote[name] == value:
                            continue
                        diffTotal += 1
                        if len(preview) < max_preview:
                            preview.append({'noteId': nid, 'field': name,
                                            'before': ankiNote[name], 'after': value})
                # ...plus ONE row for a tag change, under the reserved field
                # name '__tags__' (SPEC 4.2, revision 12 — round-3 field
                # feedback: a tags-only entry previously landed in wouldUpdate
                # with no preview row at all, so a reviewer saw a note slated
                # for an update with no visible reason). Emitted after the
                # note's field rows, values space-joined in list order.
                # 'after' is the CANONIFIED form — what the write will
                # really store — not the raw request (round-3 review fix)
                if canonTags is not None and canonTags != ankiNote.tags:
                    diffTotal += 1
                    if len(preview) < max_preview:
                        preview.append({'noteId': nid, 'field': TAGS_PREVIEW_FIELD,
                                        'before': ' '.join(ankiNote.tags),
                                        'after': ' '.join(canonTags)})
            continue

        # preservation snapshot (SPEC 31.2): this note is about to be written,
        # so capture its EXISTING cards' (queue, due, ivl) first — one query
        # per written note, nothing for unchanged/skipped ones. setdefault: a
        # repeated note id keeps the FIRST pre-write state, so the post-check
        # compares against what the CALL found, not an intermediate.
        for cid, cardQueue, cardDue, cardIvl in col.db.all(
                'select id, queue, due, ivl from cards where nid = ?', nid):
            snapshot.setdefault(cid, (cardQueue, cardDue, cardIvl))
        try:
            if fields is not None:
                for name, value in fields.items():
                    ankiNote[name] = value
            if tags is not None:
                ankiNote.tags = list(tags)
            if target is None:
                target = col.add_custom_undo_entry(undo_name)
            col.update_note(ankiNote)
            col.merge_undo_entries(target)
            updated.append(nid)
        except Exception as e:
            if atomic:
                _revert_batch(col, undo_name)
                raise _batch_error('bulkUpdateNoteFields', undo_name, 'updatedBeforeRevert', i, e, len(updated), skipped)
            skipped.append({'index': i, 'reason': str(e)})

    if dry_run:
        result = {'wouldUpdate': updated, 'unchanged': unchanged, 'skipped': skipped,
                  'undoEntry': None}
        if diff:
            # additive keys, present only when diff was requested (SPEC 4.2)
            result['preview'] = preview
            result['previewTruncated'] = diffTotal > len(preview)
        return result
    _pop_empty_undo(col, target, updated, undo_name)
    # SPEC 31.2: additive, ALWAYS present on the real response — verified
    # facts about the written notes' cards, never a promise
    suspensionPreserved, schedulingPreserved = _preservation_post_check(col, snapshot)
    return {'updated': updated, 'unchanged': unchanged, 'skipped': skipped,
            'suspensionPreserved': suspensionPreserved,
            'schedulingPreserved': schedulingPreserved,
            'undoEntry': undo_name if updated else None}


def bulk_add_tags(col, note_ids, tags, atomic=True, dry_run=False, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_TAGS
    if not isinstance(note_ids, list):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: list required')
    if not all(isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')
    if isinstance(tags, str):
        tagList = tags.split()
    elif isinstance(tags, list) and all(isinstance(t, str) for t in tags):
        tagList = [t for tag in tags for t in tag.split()]
    else:
        raise PlusError('invalid_param', 'invalid parameter: tags: string or list of strings required')
    if not tagList:
        raise PlusError('invalid_param', 'invalid parameter: tags: at least one tag required')

    updated = []
    skipped = []
    target = None
    for i, nid in enumerate(note_ids):
        try:
            ankiNote = col.get_note(nid)
        except NotFoundError:
            skipped.append({'index': i, 'reason': 'note was not found: {}'.format(nid)})
            continue
        missing = [t for t in tagList if not ankiNote.has_tag(t)]
        if not missing:
            continue
        # dry run: same no-op detection as the real path, zero writes (SPEC 15)
        if dry_run:
            updated.append(nid)
            continue
        try:
            for t in missing:
                ankiNote.add_tag(t)
            if target is None:
                target = col.add_custom_undo_entry(undo_name)
            col.update_note(ankiNote)
            col.merge_undo_entries(target)
            updated.append(nid)
        except Exception as e:
            if atomic:
                _revert_batch(col, undo_name)
                raise _batch_error('bulkAddTags', undo_name, 'updatedBeforeRevert', i, e, len(updated), skipped)
            skipped.append({'index': i, 'reason': str(e)})

    if dry_run:
        return {'wouldUpdate': updated, 'skipped': skipped, 'undoEntry': None}
    _pop_empty_undo(col, target, updated, undo_name)
    return {'updated': updated, 'skipped': skipped, 'undoEntry': undo_name if updated else None}


#
# Image occlusion
#

def add_image_occlusion_note(col, image_path=None, image_data_b64=None, image_filename=None,
                             occlusions=None, header="", back_extra="",
                             tags=None, deck_name=None, hide_all_guess_one=True,
                             undo_label=None):
    undo_name = sanitize_undo_label(undo_label)
    if (image_path is None) == (image_data_b64 is None):
        raise PlusError('invalid_param', 'invalid parameter: image: exactly one of path or data required')

    if isinstance(occlusions, str):
        occlusionsStr = occlusions
    elif isinstance(occlusions, list):
        occlusionsStr = serialize_occlusions(occlusions, hide_all_guess_one)
    else:
        raise PlusError('invalid_param', 'invalid parameter: occlusions: string or array required')

    if not isinstance(header, str):
        raise PlusError('invalid_param', 'invalid parameter: header: string required')
    if not isinstance(back_extra, str):
        raise PlusError('invalid_param', 'invalid parameter: backExtra: string required')
    tags = tags or []
    _validate_tag_list(tags, 'tags')

    if deck_name is not None and not isinstance(deck_name, str):
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    did = col.decks.id_for_name(deck_name) if deck_name else None
    if did is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))

    imageData = None
    if image_data_b64 is not None:
        if not image_filename or not isinstance(image_filename, str):
            raise PlusError('invalid_param', 'invalid parameter: image.filename: required with data')
        if not isinstance(image_data_b64, str):
            raise PlusError('invalid_param', 'invalid parameter: image.data: string required')
        try:
            # tolerate MIME/RFC-2045 line-wrapped base64 (as upstream's lenient
            # media path does) while still rejecting garbage via validate=True
            imageData = base64.b64decode(''.join(image_data_b64.split()), validate=True)
        except (binascii.Error, ValueError):
            raise PlusError('invalid_param', 'invalid parameter: image.data: invalid base64')
    else:
        if not isinstance(image_path, str) or not os.path.isfile(image_path):
            raise PlusError('not_found', 'image file was not found: {}'.format(image_path))

    # all validation done; writes start here
    col.add_image_occlusion_notetype()
    notetypeId = find_io_notetype_id(col)

    if imageData is not None:
        fname = col.media.write_data(image_filename, imageData)
        imagePath = os.path.join(col.media.dir(), fname)
    else:
        imagePath = image_path

    before = col.db.scalar('select max(id) from notes') or 0
    # undoLabel (SPEC 24): the custom entry wraps the backend add AND the deck
    # move so one relabeled undo reverts both; the media write above is not
    # undoable either way. Without a label the pre-SPEC-24 path is unchanged
    # (the backend's own entry, deck move merged into it).
    target = col.add_custom_undo_entry(undo_name) if undo_name is not None else None
    try:
        col.add_image_occlusion_note(notetypeId, imagePath, occlusionsStr, header, back_extra, list(tags))
        if target is not None:
            col.merge_undo_entries(target)
        nid = col.db.scalar('select id from notes where id > ?', before)
        if nid is None:
            raise PlusError('internal', 'image occlusion note was not created')
        cardIds = col.db.list('select id from cards where nid = ? order by ord', nid)

        currentDids = set(col.db.list('select distinct did from cards where nid = ?', nid))
        if cardIds and currentDids != {did}:
            mergeTarget = target if target is not None else col.undo_status().last_step
            col.set_deck(cardIds, did)
            col.merge_undo_entries(mergeTarget)
    except Exception:
        if target is not None:
            _revert_batch(col, undo_name)
        raise

    # undoEntry always reports the ACTUAL top-of-stack entry name (SPEC 24):
    # the sanitized label when given, else the backend's own entry name
    return {'noteId': nid, 'cardIds': cardIds, 'undoEntry': col.undo_status().undo}


def get_image_occlusion_note(col, note_id):
    if isinstance(note_id, bool) or not isinstance(note_id, int):
        raise PlusError('invalid_param', 'invalid parameter: noteId: int required')

    resp = col.get_image_occlusion_note(note_id)
    if resp.WhichOneof('value') != 'note':
        raise PlusError('not_found', 'could not read image occlusion note {}: {}'.format(note_id, resp.error))

    note = resp.note
    return {
        'imageFilename': note.image_file_name,
        'occlusions': parse_io_response_occlusions(note),
        'header': note.header,
        'backExtra': note.back_extra,
        'tags': list(note.tags),
        'occludeInactive': note.occlude_inactive,
    }


def update_image_occlusion_note(col, note_id, occlusions=None, header=None,
                                back_extra=None, tags=None, hide_all_guess_one=True,
                                undo_label=None):
    undo_name = sanitize_undo_label(undo_label)
    if isinstance(note_id, bool) or not isinstance(note_id, int):
        raise PlusError('invalid_param', 'invalid parameter: noteId: int required')
    try:
        ankiNote = col.get_note(note_id)
    except NotFoundError:
        raise PlusError('not_found', 'note was not found: {}'.format(note_id))
    if ankiNote.note_type().get('originalStockKind') != IO_STOCK_KIND:
        raise PlusError('validation_error', 'note is not an image occlusion note: {}'.format(note_id))

    if occlusions is None:
        occlusionsStr = None
    elif isinstance(occlusions, str):
        occlusionsStr = occlusions
    elif isinstance(occlusions, list):
        occlusionsStr = serialize_occlusions(occlusions, hide_all_guess_one)
    else:
        raise PlusError('invalid_param', 'invalid parameter: occlusions: string or array required')
    if header is not None and not isinstance(header, str):
        raise PlusError('invalid_param', 'invalid parameter: header: string required')
    if back_extra is not None and not isinstance(back_extra, str):
        raise PlusError('invalid_param', 'invalid parameter: backExtra: string required')
    if tags is not None:
        _validate_tag_list(tags, 'tags')

    # the backend updater requires every field; backfill omitted ones from the note
    indexes = col._backend.get_image_occlusion_fields(ankiNote.mid)
    if occlusionsStr is None:
        occlusionsStr = ankiNote.fields[indexes.occlusions]
    if header is None:
        header = ankiNote.fields[indexes.header]
    if back_extra is None:
        back_extra = ankiNote.fields[indexes.back_extra]
    if tags is None:
        tags = ankiNote.tags

    # no-op pre-detection (SPEC 4.6/24, revision 11 — same read-only
    # unchanged-detection convention as SPEC 4.2/4.3): when every resolved
    # value already byte-matches the note, the backend performs zero undoable
    # writes and rslib drops its own empty undo step, so reading
    # undo_status().undo afterwards would report an UNRELATED older entry
    # (and a labeled call would leave an empty do-nothing custom entry,
    # violating Deviation #7). Return before any entry is created.
    if (occlusionsStr == ankiNote.fields[indexes.occlusions]
            and header == ankiNote.fields[indexes.header]
            and back_extra == ankiNote.fields[indexes.back_extra]
            and list(tags) == ankiNote.tags):
        return {'undoEntry': None}

    # undoLabel (SPEC 24): wrap the backend update in a relabeled custom entry
    # when a label was given; the default path stays the backend's own entry
    if undo_name is not None:
        target = col.add_custom_undo_entry(undo_name)
        try:
            col.update_image_occlusion_note(note_id, occlusionsStr, header, back_extra, list(tags))
            col.merge_undo_entries(target)
        except Exception:
            _revert_batch(col, undo_name)
            raise
    else:
        col.update_image_occlusion_note(note_id, occlusionsStr, header, back_extra, list(tags))
    # contract change (SPEC 24, was null): report the ACTUAL undo entry name.
    # Safe here: the no-op pre-detection above guarantees the backend wrote
    # (and pushed) an entry, so the top of the stack is ours.
    return {'undoEntry': col.undo_status().undo}


#
# Image cropping (SPEC 11)
#

def _validate_crop_rect(rect):
    if not isinstance(rect, dict):
        raise PlusError('invalid_param', 'invalid parameter: rect: object required')
    for key in ('left', 'top', 'width', 'height'):
        value = rect.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PlusError('invalid_param', 'invalid parameter: rect: {} must be a number'.format(key))
    left, top = float(rect['left']), float(rect['top'])
    width, height = float(rect['width']), float(rect['height'])
    if not (0 <= left <= 1) or not (0 <= top <= 1):
        raise PlusError('invalid_param', 'invalid parameter: rect: left and top must be within 0-1')
    if not (0 < width <= 1) or not (0 < height <= 1):
        raise PlusError('invalid_param', 'invalid parameter: rect: width and height must be within 0-1')
    return left, top, width, height


def _crop_media_image(col, filename, rect):
    """Load a media image, crop it per the normalized rect, and encode the
    result. Pure read: returns (newName, data, (cx, cy, cw, ch), imgW, imgH)
    without writing anything; callers store data via col.media.write_data.

    PyQt6 is imported lazily so importing this module stays Qt-free; QImage
    load/crop/save needs no Q(Gui)Application on this build (probe-verified).
    """
    left, top, width, height = _validate_crop_rect(rect)
    if not isinstance(filename, str) or not filename:
        raise PlusError('invalid_param', 'invalid parameter: filename: string required')
    if os.path.basename(filename) != filename:
        raise PlusError('invalid_param', 'invalid parameter: filename: bare media filename required')
    path = os.path.join(col.media.dir(), filename)
    if not os.path.isfile(path):
        raise PlusError('not_found', 'media file was not found: {}'.format(filename))

    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRect
    from PyQt6.QtGui import QImage

    img = QImage(path)
    if img.isNull() or img.width() < 1 or img.height() < 1:
        raise PlusError('unsupported_format', 'could not load image: {} (unsupported or corrupt format)'.format(filename))
    imgW, imgH = img.width(), img.height()

    # QImage.copy PADS (does not clamp) when the rect leaves the image, and
    # padded output is explicitly forbidden -> clamp the pixel rect ourselves
    cx = max(0, min(int(round(left * imgW)), imgW))
    cy = max(0, min(int(round(top * imgH)), imgH))
    cw = min(int(round(width * imgW)), imgW - cx)
    ch = min(int(round(height * imgH)), imgH - cy)
    if cw < 1 or ch < 1:
        raise PlusError('invalid_param', 'invalid parameter: rect: selects an empty area of {} ({}x{})'.format(
            filename, imgW, imgH))

    cropped = img.copy(QRect(cx, cy, cw, ch))

    stem, ext = os.path.splitext(filename)
    fmt = ext[1:].lower()
    if fmt in CROP_WRITE_FORMATS:
        newName = '{}-crop{}'.format(stem, ext)
    else:
        fmt = 'png'  # readable but not writable format (gif/svg/pdf/...): re-encode
        newName = '{}-crop.png'.format(stem)

    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = cropped.save(buf, fmt)
    buf.close()
    if not ok:
        raise PlusError('unsupported_format', 'could not encode cropped image as {}: {}'.format(fmt, filename))
    return newName, bytes(ba), (cx, cy, cw, ch), imgW, imgH


def crop_image(col, filename, rect, note_ids=None, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_CROP_IMAGE
    notes = []
    if note_ids is not None:
        if not isinstance(note_ids, list) or not all(
                isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids):
            raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')
        for nid in dict.fromkeys(note_ids):  # dedupe: one Note object per id
            try:
                notes.append(col.get_note(nid))
            except NotFoundError:
                raise PlusError('not_found', 'note was not found: {}'.format(nid))

    newName, data, (_cx, _cy, cw, ch), _imgW, _imgH = _crop_media_image(col, filename, rect)

    # writes start here; the original media file is never touched
    fname = col.media.write_data(newName, data)

    # boundary-guarded so 'a.png' never matches inside 'banana.png'; the
    # callable replacement inserts the new name literally (no \-escape parsing)
    pattern = re.compile(r'(?<![\w./\\-])' + re.escape(filename) + r'(?![\w.-])')
    updated = []
    target = None
    for ankiNote in notes:
        changed = False
        for i, value in enumerate(ankiNote.fields):
            newValue, count = pattern.subn(lambda match: fname, value)
            if count:
                ankiNote.fields[i] = newValue
                changed = True
        if not changed:
            continue
        if target is None:
            target = col.add_custom_undo_entry(undo_name)
        try:
            col.update_note(ankiNote)
            col.merge_undo_entries(target)
        except Exception as e:
            _revert_batch(col, undo_name)
            raise PlusError('batch_reverted', 'cropImage failed (note updates reverted): {}'.format(e))
        updated.append(ankiNote.id)

    return {'newFilename': fname, 'width': cw, 'height': ch, 'notesUpdated': updated,
            'undoEntry': undo_name if updated else None}


def crop_image_occlusion_image(col, note_id, rect, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_CROP_IO
    if isinstance(note_id, bool) or not isinstance(note_id, int):
        raise PlusError('invalid_param', 'invalid parameter: noteId: int required')
    try:
        ankiNote = col.get_note(note_id)
    except NotFoundError:
        raise PlusError('not_found', 'note was not found: {}'.format(note_id))
    if ankiNote.note_type().get('originalStockKind') != IO_STOCK_KIND:
        raise PlusError('validation_error', 'note is not an image occlusion note: {}'.format(note_id))

    ioNote = get_image_occlusion_note(col, note_id)
    filename = ioNote['imageFilename']
    if not filename:
        raise PlusError('validation_error', 'image occlusion note has no image file: {}'.format(note_id))

    # refuse anything the rect-only serializer (SPEC 5) cannot re-emit losslessly
    shapes = ioNote['occlusions']
    oiValues = set()
    for entry in shapes:
        if entry['shape'] != 'rect':
            raise PlusError('validation_error',
                            'cropImageOcclusionImage supports rect occlusions only; '
                            'note {} contains a {} shape'.format(note_id, entry['shape']))
        if 'left' not in entry:
            raise PlusError('validation_error', 'could not parse rect occlusion on note {}'.format(note_id))
        properties = entry.get('properties') or {}
        extra = sorted(set(properties) - {'oi'})
        if extra:
            raise PlusError('validation_error',
                            'cropImageOcclusionImage cannot preserve occlusion properties {} '
                            'on note {}'.format(', '.join(extra), note_id))
        oiValues.add(properties.get('oi'))
    # serialize_occlusions applies one note-level oi flag to every shape; mixed
    # per-shape oi (only possible on hand-edited fields -- Anki's editor sets
    # oi globally) cannot be represented, so refuse rather than homogenize
    if len(oiValues) > 1:
        raise PlusError('validation_error',
                        'cropImageOcclusionImage cannot preserve mixed oi flags '
                        'on note {}'.format(note_id))

    newName, data, (cx, cy, cw, ch), imgW, imgH = _crop_media_image(col, filename, rect)

    # remap in pixel space of the ORIGINAL image (SPEC 11.2)
    kept = []
    clippedCount = 0
    droppedCount = 0
    for entry in shapes:
        x0 = entry['left'] * imgW
        y0 = entry['top'] * imgH
        x1 = x0 + entry['width'] * imgW
        y1 = y0 + entry['height'] * imgH
        nx0, ny0 = max(x0, cx), max(y0, cy)
        nx1, ny1 = min(x1, cx + cw), min(y1, cy + ch)
        newWidth = (nx1 - nx0) / cw
        newHeight = (ny1 - ny0) / ch
        # entirely outside the crop, or a sliver that io_num's 4-decimal
        # serialization would collapse to zero size: unrepresentable -> drop
        if (nx1 <= nx0 or ny1 <= ny0
                or float('{:.4f}'.format(newWidth)) == 0
                or float('{:.4f}'.format(newHeight)) == 0):
            droppedCount += 1
            continue
        if (x0 < nx0 - CLIP_EPS_PX or y0 < ny0 - CLIP_EPS_PX
                or x1 > nx1 + CLIP_EPS_PX or y1 > ny1 + CLIP_EPS_PX):
            clippedCount += 1
        kept.append({'left': (nx0 - cx) / cw, 'top': (ny0 - cy) / ch,
                     'width': newWidth, 'height': newHeight,
                     'ordinal': entry['ordinal']})

    if not kept:
        raise PlusError('validation_error', 'crop would remove all occlusions on note {}'.format(note_id))

    occlusionsStr = serialize_occlusions(kept, hide_all_guess_one=ioNote['occludeInactive'])

    indexes = col._backend.get_image_occlusion_fields(ankiNote.mid)
    header = ankiNote.fields[indexes.header]
    backExtra = ankiNote.fields[indexes.back_extra]

    # media write first: not undoable, but it only ADDS a new file
    fname = col.media.write_data(newName, data)

    target = col.add_custom_undo_entry(undo_name)
    try:
        # same raw format the backend itself writes to the Image field
        ankiNote.fields[indexes.image] = '<img src="{}">'.format(fname)
        col.update_note(ankiNote)
        col.merge_undo_entries(target)
        col.update_image_occlusion_note(note_id, occlusionsStr, header, backExtra, list(ankiNote.tags))
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted', 'cropImageOcclusionImage failed (changes reverted): {}'.format(e))

    cardIds = col.db.list('select id from cards where nid = ? order by ord', note_id)
    return {'newFilename': fname, 'occlusionsKept': len(kept),
            'occlusionsClipped': clippedCount, 'occlusionsDropped': droppedCount,
            'cardIds': cardIds, 'undoEntry': undo_name}


#
# Review history
#

def query_revlog(col, card_ids=None, note_ids=None, deck_name=None,
                 since_ms=None, until_ms=None, limit=5000, offset=0):
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise PlusError('invalid_param', 'invalid parameter: limit: must be >= 1')
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise PlusError('invalid_param', 'invalid parameter: offset: int >= 0 required')

    def validated_ids(name, values):
        if not isinstance(values, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            raise PlusError('invalid_param', 'invalid parameter: {}: ints required'.format(name))
        return values

    empty = {'rows': [], 'total': 0, 'truncated': False, 'nextOffset': None}

    # id filters are chunked to stay under SQLite's bound-variable cap; ids
    # are deduped first (dict.fromkeys — order is irrelevant, rows re-sort on
    # r.id) so each id lands in exactly one chunk and every (card chunk x
    # note chunk) combination selects a disjoint set of rows: the per-query
    # results union cleanly (no duplicate rows, COUNTs sum exactly) and only
    # need a re-sort + trim.
    card_chunks = [None]
    if card_ids is not None:
        card_ids = list(dict.fromkeys(validated_ids('cardIds', card_ids)))
        if not card_ids:
            return empty
        card_chunks = [card_ids[i:i + SQL_IN_CHUNK] for i in range(0, len(card_ids), SQL_IN_CHUNK)]

    note_chunks = [None]
    if note_ids is not None:
        note_ids = list(dict.fromkeys(validated_ids('noteIds', note_ids)))
        if not note_ids:
            return empty
        note_chunks = [note_ids[i:i + SQL_IN_CHUNK] for i in range(0, len(note_ids), SQL_IN_CHUNK)]

    baseConditions = []
    baseArgs = []

    if deck_name is not None:
        if not isinstance(deck_name, str):
            raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
        did = col.decks.id_for_name(deck_name)
        if did is None:
            raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
        # id-based descendant lookup: immune to the caller's deckName casing
        # (id_for_name matches case-insensitively, stored names may differ)
        dids = sorted(set(col.decks.deck_and_child_ids(did)))
        baseConditions.append('(case when c.odid != 0 then c.odid else c.did end) in ({})'.format(','.join('?' * len(dids))))
        baseArgs.extend(dids)

    if since_ms is not None:
        if isinstance(since_ms, bool) or not isinstance(since_ms, int):
            raise PlusError('invalid_param', 'invalid parameter: sinceMs: int required')
        baseConditions.append('r.id >= ?')
        baseArgs.append(since_ms)

    if until_ms is not None:
        if isinstance(until_ms, bool) or not isinstance(until_ms, int):
            raise PlusError('invalid_param', 'invalid parameter: untilMs: int required')
        baseConditions.append('r.id < ?')
        baseArgs.append(until_ms)

    multi = len(card_chunks) * len(note_chunks) > 1
    rawRows = []
    total = 0
    for cardChunk in card_chunks:
        for noteChunk in note_chunks:
            conditions = list(baseConditions)
            args = list(baseArgs)
            if cardChunk is not None:
                conditions.append('r.cid in ({})'.format(','.join('?' * len(cardChunk))))
                args.extend(cardChunk)
            if noteChunk is not None:
                conditions.append('c.nid in ({})'.format(','.join('?' * len(noteChunk))))
                args.extend(noteChunk)
            fromWhere = 'from revlog r left join cards c on c.id = r.cid where 1=1'
            for condition in conditions:
                fromWhere += ' and ' + condition
            # chunk pairs select disjoint row sets, so the per-pair COUNTs sum
            # to the full match count (one cheap COUNT per pair, same WHERE)
            total += col.db.scalar('select count(*) ' + fromWhere, *args) or 0
            sql = ('select r.id, r.cid, c.nid, r.ease, r.ivl, r.lastIvl, r.factor, r.time, r.type '
                   + fromWhere + ' order by r.id asc limit ?')
            if multi:
                # the global rows [offset, offset+limit) are contained in the
                # union of each chunk pair's first offset+limit rows
                args.append(offset + limit)
            else:
                # single chunk pair: page directly in SQL
                sql += ' offset ?'
                args.extend([limit, offset])
            rawRows.extend(col.db.all(sql, *args))

    if multi:
        rawRows.sort(key=lambda row: row[0])
        rawRows = rawRows[offset:offset + limit]

    rows = []
    for rid, cid, nid, ease, ivl, lastIvl, factor, timeMs, rtype in rawRows:
        rows.append({
            'id': rid,
            'cardId': cid,
            'noteId': nid,
            'ease': ease,
            'interval': ivl,
            'lastInterval': lastIvl,
            'factor': factor,
            'timeMs': timeMs,
            'type': rtype,
            'reviewedAt': rid,
        })
    # tell the caller what happened, not just what they asked for: truncated
    # distinguishes "exactly limit rows exist" from "more rows remain"
    truncated = offset + len(rows) < total
    return {'rows': rows, 'total': total, 'truncated': truncated,
            'nextOffset': offset + len(rows) if truncated else None}


#
# Backup
#

def create_backup(col, force=True):
    if not isinstance(force, bool):
        raise PlusError('invalid_param', 'invalid parameter: force: boolean required')

    folder = os.path.join(os.path.dirname(col.path), 'backups')
    os.makedirs(folder, exist_ok=True)
    created = col.create_backup(backup_folder=folder, force=force, wait_for_completion=True)
    return {'created': created}


#
# Card rendering (SPEC 12)
#

RENDER_FORMATS = ('html', 'body', 'text')

# how the notetype stylesheet is delivered (SPEC 12, revision 12 — round-3
# field feedback: 50 rendered cards measured 314,564 B of which 265,350 B
# (90%) was the SAME AnKing stylesheet repeated once per card).
#   'perCard'    per-card 'css' key, today's behavior (default for html/body)
#   'byNotetype' one top-level cssByNotetype {notetypeName: css}, no per-card css
#   'omit'       no css anywhere (default for format 'text', where it is
#                meaningless — the rendered text carries no markup to style)
RENDER_CSS_MODES = ('perCard', 'byNotetype', 'omit')

# matched open/close pairs only, non-greedy, case-insensitive, dot-matches-
# newline; an unclosed <script>/<style> block is left in place (format 'body')
_SCRIPT_BLOCK_RE = re.compile(r'(?si)<script\b.*?</script\s*>')
_STYLE_BLOCK_RE = re.compile(r'(?si)<style\b.*?</style\s*>')


def _render_format_text(col, html, render_format):
    if render_format == 'body':
        return _STYLE_BLOCK_RE.sub('', _SCRIPT_BLOCK_RE.sub('', html))
    if render_format == 'text':
        # same strip helper + conventions as notesSlim (SPEC 13): visible text
        # only, media filenames preserved, cloze markup verbatim
        return col._backend.html_to_text_line(text=html, preserve_media_filenames=True)
    return html


def render_card(col, card_ids, render_format='html', css_mode=None):
    if not isinstance(card_ids, list) or not all(
            isinstance(cid, int) and not isinstance(cid, bool) for cid in card_ids):
        raise PlusError('invalid_param', 'invalid parameter: cardIds: ints required')
    if render_format not in RENDER_FORMATS:
        raise PlusError('invalid_param', 'invalid parameter: format: one of {} required'.format(
            ', '.join(RENDER_FORMATS)))
    if css_mode is not None and css_mode not in RENDER_CSS_MODES:
        raise PlusError('invalid_param', 'invalid parameter: cssMode: one of {} required'.format(
            ', '.join(RENDER_CSS_MODES)))
    if css_mode is None:
        # format-dependent default (SPEC 12, revision 12): css is meaningless
        # for 'text'. An explicit cssMode ALWAYS wins, including cssMode
        # 'perCard' with format 'text'.
        css_mode = 'omit' if render_format == 'text' else 'perCard'

    cards = []
    cssByNotetype = {}
    for cid in card_ids:
        try:
            card = col.get_card(cid)
        except NotFoundError:
            cards.append({'cardId': cid, 'error': 'card was not found: {}'.format(cid)})
            continue
        try:
            out = card.render_output()
            notetype = card.note_type()['name']
            entry = {
                'cardId': cid,
                # rendered template HTML WITHOUT the notetype-CSS <style>
                # wrapper (css ships separately so clients can wrap — or not —
                # themselves); template-authored <style>/<script> blocks ARE
                # part of that HTML and survive verbatim under format 'html'
                'question': _render_format_text(col, out.question_text, render_format),
                'answer': _render_format_text(col, out.answer_text, render_format),
                # current_deck_id() = odid or did: home deck for filtered cards
                'deckName': col.decks.name(card.current_deck_id()),
                'modelName': notetype,
                # 'notetype' (revision 12): the key cssByNotetype is keyed by,
                # present in EVERY cssMode. 'modelName' is the same string,
                # kept for compat with upstream AnkiConnect's naming.
                'notetype': notetype,
                'ord': card.ord,
            }
            if css_mode == 'perCard':
                entry['css'] = out.css
            elif css_mode == 'byNotetype':
                # first render of a notetype wins; the stylesheet is a
                # property of the notetype, identical for all its cards
                cssByNotetype.setdefault(notetype, out.css)
            cards.append(entry)
        except Exception as e:
            cards.append({'cardId': cid, 'error': 'could not render card {}: {}'.format(cid, e)})
    if css_mode == 'byNotetype':
        # present only in this mode, so the other two shapes are byte-unchanged
        return {'cards': cards, 'cssByNotetype': cssByNotetype}
    return {'cards': cards}


#
# Slim note reads (SPEC 13)
#

def _existing_note_ids(col, ids):
    """Set of the given note ids that still exist. One chunked read-only
    existence select (SPEC 13, revision 12 — the noteIds path's honest
    'total'/'missing' needs to know about ids OUTSIDE the current page, which
    a per-page col.get_note loop cannot see). Read-only select of note ids:
    the same 'note-id/card-id location select' family the HARD RULES allow.

    COST, disclosed (round-3 review): this runs on EVERY page over the WHOLE
    requested list, because window-independent total/missing is the point.
    A full paged pass over N ids at page size L is therefore O(N^2/L), not
    O(N). Measured ~0.83 us/id on a scratch collection: ~1 ms added over a
    full pass at N=500, ~103 ms at N=5,000, ~1.7 s at N=20,000 (limit 200).
    No opt-out param by design — a flag to skip it would be a flag to
    reinstate the revision-12 lie; SPEC 13 tells callers to read
    total/missing off the first page and carry them instead."""
    found = set()
    unique = list(dict.fromkeys(ids))
    for start in range(0, len(unique), SQL_IN_CHUNK):
        chunk = unique[start:start + SQL_IN_CHUNK]
        found.update(col.db.list(
            'select id from notes where id in ({})'.format(','.join('?' * len(chunk))),
            *chunk))
    return found


def notes_slim(col, query=None, note_ids=None, fields=None, strip_html=True,
               max_field_length=400, offset=0, limit=200,
               omit_empty_fields=False):
    if (query is None) == (note_ids is None):
        raise PlusError('invalid_param', 'invalid parameter: query: exactly one of query or noteIds required')
    if query is not None and not isinstance(query, str):
        raise PlusError('invalid_param', 'invalid parameter: query: string required')
    if note_ids is not None and (not isinstance(note_ids, list) or not all(
            isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids)):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')
    if fields is not None:
        _validate_tag_list(fields, 'fields')
    if not isinstance(strip_html, bool):
        raise PlusError('invalid_param', 'invalid parameter: stripHtml: boolean required')
    if not isinstance(omit_empty_fields, bool):
        raise PlusError('invalid_param', 'invalid parameter: omitEmptyFields: boolean required')
    if isinstance(max_field_length, bool) or not isinstance(max_field_length, int) or max_field_length < 0:
        raise PlusError('invalid_param', 'invalid parameter: maxFieldLength: int >= 0 required')
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise PlusError('invalid_param', 'invalid parameter: offset: int >= 0 required')
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise PlusError('invalid_param', 'invalid parameter: limit: must be >= 1')
    limit = min(limit, NOTES_SLIM_LIMIT_CAP)

    if query is not None:
        try:
            # order=False is the fastest path; sorting ids ourselves gives a
            # deterministic ascending-noteId (creation) order for pagination
            ids = sorted(col.find_notes(query, order=False))
        except SearchError as e:
            raise PlusError('invalid_param', 'invalid parameter: query: {}'.format(e))
        # every id came out of the search: all of them exist
        total = len(ids)
        missing = []
        exists = None
    else:
        ids = list(note_ids)  # caller order preserved, duplicates included
        # SPEC 13, revision 12 (round-3 field feedback, DELIBERATE BREAKING
        # CHANGE): 'total' used to be len(requested ids) — it counted ids that
        # no longer exist, so [real, fake, real, fake] reported total 4 with 2
        # notes and 3 stale ids reported total 3 with an empty page plus a
        # nextOffset pointing at another empty page. total is now the number
        # of requested entries that were FOUND, the stale ones are named in
        # 'missing', and the invariant len(noteIds) == total + len(missing)
        # holds on every page (duplicates counted on both sides).
        found = _existing_note_ids(col, ids)
        exists = [nid in found for nid in ids]
        total = sum(exists)
        missing = [nid for nid, ok in zip(ids, exists) if not ok]

    wanted = set(fields) if fields is not None else None

    notes = []
    for nid in ids[offset:offset + limit]:
        try:
            ankiNote = col.get_note(nid)
        except NotFoundError:
            # noteIds path only: stale id, omitted from the page (SPEC 13)
            # and named in 'missing'; pages may run short of limit
            continue
        model = ankiNote.note_type()
        outFields = {}
        truncatedFields = []
        for fld in model['flds']:
            name = fld['name']
            if wanted is not None and name not in wanted:
                continue
            text = ankiNote[name]
            if strip_html:
                # module-level anki.utils.html_to_text_line routes through the
                # collection-less current_i18n backend and raises headless;
                # the open collection's backend works everywhere (SPEC 13)
                text = col._backend.html_to_text_line(text=text, preserve_media_filenames=True)
            if max_field_length and len(text) > max_field_length:
                text = text[:max_field_length] + '…'
                # explicit truncation signal: the trailing '…' alone is
                # ambiguous (a field may genuinely end in one)
                truncatedFields.append(name)
            if omit_empty_fields and text == '':
                # SPEC 13, revision 12: drop the key entirely. The test is on
                # the value that WOULD be emitted, so under stripHtml=true a
                # field holding only markup ('<br>') also drops out. Measured
                # on a 19-field AnKing-derived notetype with 4 fields
                # populated: 49% smaller AND faster (0.68 ms -> 0.29 ms).
                continue
            outFields[name] = text
        notes.append({
            'noteId': ankiNote.id,
            'modelName': model['name'],
            'tags': list(ankiNote.tags),
            'fields': outFields,
            'truncatedFields': truncatedFields,
        })

    # pagination window is over the ID LIST (which is what offset/limit slice),
    # not over 'total' — under noteIds the two are no longer the same number.
    # nextOffset is suppressed when no FOUND id remains past the window, so a
    # pager is never sent after a page that can only come back empty (SPEC 13,
    # revision 12). Query path: every id exists, so this is the old rule.
    window = offset + limit
    hasMore = window < len(ids) if exists is None else any(
        exists[i] for i in range(window, len(ids)))
    nextOffset = window if hasMore else None
    return {'total': total, 'notes': notes, 'missing': missing,
            'nextOffset': nextOffset}


#
# Media thumbnails (SPEC 14)
#

def media_thumbnails(col, filenames, max_dim=320, image_format='jpeg', quality=70):
    """Pure read: encodes scaled-down copies to base64, writes nothing.

    PyQt6 is imported lazily so importing this module stays Qt-free; QImage
    load/scale/save needs no Q(Gui)Application on this build (probe-verified).
    """
    if not isinstance(filenames, list) or not all(isinstance(f, str) for f in filenames):
        raise PlusError('invalid_param', 'invalid parameter: filenames: list of strings required')
    if isinstance(max_dim, bool) or not isinstance(max_dim, int) or max_dim < 1:
        raise PlusError('invalid_param', 'invalid parameter: maxDim: must be >= 1')
    max_dim = min(max_dim, THUMBNAIL_DIM_CAP)
    if image_format not in THUMBNAIL_FORMATS:
        raise PlusError('invalid_param', 'invalid parameter: format: jpeg or png required')
    if isinstance(quality, bool) or not isinstance(quality, int) or not (0 <= quality <= 100):
        raise PlusError('invalid_param', 'invalid parameter: quality: int 0-100 required')
    if not filenames:
        return {'thumbnails': []}

    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt
    from PyQt6.QtGui import QImage

    mediaDir = col.media.dir()
    thumbnails = []
    for filename in filenames:
        if not filename or os.path.basename(filename) != filename:
            thumbnails.append({'filename': filename,
                               'error': 'invalid parameter: filenames: bare media filename required'})
            continue
        path = os.path.join(mediaDir, filename)
        if not os.path.isfile(path):
            thumbnails.append({'filename': filename,
                               'error': 'media file was not found: {}'.format(filename)})
            continue
        img = QImage(path)
        if img.isNull() or img.width() < 1 or img.height() < 1:
            thumbnails.append({'filename': filename,
                               'error': 'could not load image: {} (unsupported or corrupt format)'.format(filename)})
            continue
        # scale only when a side exceeds the cap: this conditional is the
        # never-upscale guarantee (QImage.scaled itself happily upscales)
        if img.width() > max_dim or img.height() > max_dim:
            img = img.scaled(max_dim, max_dim, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        ok = img.save(buf, image_format, quality if image_format == 'jpeg' else -1)
        buf.close()
        if not ok:
            thumbnails.append({'filename': filename,
                               'error': 'could not encode thumbnail as {}: {}'.format(image_format, filename)})
            continue
        thumbnails.append({
            'filename': filename,
            'data': base64.b64encode(bytes(ba)).decode('ascii'),
            'width': img.width(),
            'height': img.height(),
        })
    return {'thumbnails': thumbnails}


#
# Media membership & bulk store (SPEC 22, 23)
#

def media_exists(col, filenames):
    """Pure read (SPEC 22): which of these bare filenames exist in the media
    folder. Results in input order. A malformed or path-carrying name is
    simply exists:false (it can never name a stored media file); only a
    non-string entry is a hard parameter error. Rationale (round-2 field
    feedback): a caller pulled 4.22 MB via getMediaFilesNames to answer a
    13-name membership test.

    actualName (revision 12, round-3 field feedback): APFS/NTFS answer
    os.path.isfile case-insensitively, so 'BSOM_L2_S3A.PNG' reports exists
    for a stored 'bsom_l2_s3a.png' — and that name 404s on AnkiWeb/Linux/iOS.
    When the requested string is not byte-identical to the stored one,
    actualName carries the TRUE on-disk spelling; null when it matches
    exactly (or when the file does not exist). The media DB is deliberately
    NOT the oracle here: files dropped into the media folder outside Anki are
    absent from media.db2 and are not added by col.media.check()
    (probe-verified), so a DB lookup would report exists:false for real
    files. The directory listing is read at most once per call (~2 ms per
    5,000 files, measured) and only when something actually exists."""
    if not isinstance(filenames, list) or not all(isinstance(f, str) for f in filenames):
        raise PlusError('invalid_param', 'invalid parameter: filenames: list of strings required')

    mediaDir = col.media.dir()
    listing = None   # raw os.listdir names, read lazily
    folded = None    # NFC-casefolded name -> sorted list of raw names
    results = []
    for filename in filenames:
        exists = bool(filename) and os.path.basename(filename) == filename \
            and os.path.isfile(os.path.join(mediaDir, filename))
        actualName = None
        if exists:
            if listing is None:
                listing = set(os.listdir(mediaDir))
                folded = {}
                for entry in sorted(listing):
                    folded.setdefault(_nfc(entry).casefold(), []).append(entry)
            if filename not in listing:
                # case and/or unicode-normalization drift; ties (a
                # case-sensitive volume holding several matches) resolve to
                # the first in sorted order — deterministic, documented
                candidates = folded.get(_nfc(filename).casefold())
                actualName = candidates[0] if candidates else None
        results.append({'filename': filename, 'exists': exists,
                        'actualName': actualName})
    return {'results': results}


def store_media_files_bulk(col, files):
    """Store many media files in one call (SPEC 23). Per-item results in
    input order: {requested, actual} on success — actual is the filename anki
    actually stored, making its dedup/rename decision visible (same-name+
    same-bytes dedups to the same name, same-name+different-bytes renames) —
    or {requested, error} on a per-item failure. Media writes are not
    undoable (upstream storeMediaFile precedent); no undo entry is created.
    Rationale (round-2 field feedback): callers stored files blind, then
    pulled the full media listing to verify."""
    if not isinstance(files, list):
        raise PlusError('invalid_param', 'invalid parameter: files: list required')

    stored = []
    for i, entry in enumerate(files):
        if not isinstance(entry, dict):
            stored.append({'requested': None,
                           'error': 'invalid parameter: files[{}]: object required'.format(i)})
            continue
        filename = entry.get('filename')
        requested = filename if isinstance(filename, str) else None

        def item_error(message):
            return {'requested': requested, 'error': message}

        unknown = sorted(set(entry) - {'filename', 'data', 'path'})
        if unknown:
            stored.append(item_error('invalid parameter: files[{}]: unknown key(s): {}'.format(
                i, ', '.join(str(key) for key in unknown))))
            continue
        if not isinstance(filename, str) or not filename:
            stored.append(item_error('invalid parameter: files[{}].filename: string required'.format(i)))
            continue
        if os.path.basename(filename) != filename:
            stored.append(item_error('invalid parameter: files[{}].filename: bare media filename required'.format(i)))
            continue
        data = entry.get('data')
        path = entry.get('path')
        if (data is None) == (path is None):
            stored.append(item_error('invalid parameter: files[{}]: exactly one of data or path required'.format(i)))
            continue

        if data is not None:
            if not isinstance(data, str):
                stored.append(item_error('invalid parameter: files[{}].data: string required'.format(i)))
                continue
            try:
                # same lenient-base64 rule as addImageOcclusionNote (SPEC 4.4)
                payload = base64.b64decode(''.join(data.split()), validate=True)
            except (binascii.Error, ValueError):
                stored.append(item_error('invalid parameter: files[{}].data: invalid base64'.format(i)))
                continue
        else:
            if not isinstance(path, str) or not path:
                stored.append(item_error('invalid parameter: files[{}].path: string required'.format(i)))
                continue
            expanded = os.path.expanduser(path)
            if not os.path.isabs(expanded):
                stored.append(item_error('invalid parameter: files[{}].path: absolute path required'.format(i)))
                continue
            if not os.path.isfile(expanded):
                stored.append(item_error('media source file was not found: {}'.format(path)))
                continue
            try:
                with open(expanded, 'rb') as handle:
                    payload = handle.read()
            except OSError as e:
                stored.append(item_error('could not read file: {}: {}'.format(path, e)))
                continue

        try:
            actual = col.media.write_data(filename, payload)
        except Exception as e:
            stored.append(item_error('could not store media file {}: {}'.format(filename, e)))
            continue
        stored.append({'requested': filename, 'actual': actual})
    return {'stored': stored}


#
# Scheduler bulk ops (SPEC 16)
#

def _existing_cards(col, card_ids):
    """Dedupe card ids (first occurrence wins) and drop ids with no card,
    returning [(cid, queue)]. Read-only. Keeps backend behavior on unknown
    ids out of the contract entirely (SPEC 16)."""
    if not isinstance(card_ids, list) or not all(
            isinstance(cid, int) and not isinstance(cid, bool) for cid in card_ids):
        raise PlusError('invalid_param', 'invalid parameter: cardIds: ints required')
    existing = []
    for cid in dict.fromkeys(card_ids):
        try:
            existing.append((cid, col.get_card(cid).queue))
        except NotFoundError:
            continue
    return existing


def bulk_suspend(col, card_ids, suspend=True, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_SUSPEND
    if not isinstance(suspend, bool):
        raise PlusError('invalid_param', 'invalid parameter: suspend: boolean required')
    existing = _existing_cards(col, card_ids)

    if suspend:
        # suspending an already-suspended card is a no-op; buried cards DO
        # change (queue -2/-3 -> -1), so they count as pending
        pending = [cid for cid, queue in existing if queue != QUEUE_SUSPENDED]
    else:
        # the backend restore op unsuspends AND unburies: every negative
        # queue changes, so all of them count as pending (SPEC Deviation #8)
        pending = [cid for cid, queue in existing if queue < 0]
    if not pending:
        return {'changed': 0, 'changedIds': [], 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        if suspend:
            # OpChangesWithCount: backend-authoritative changed count
            changed = col.sched.suspend_cards(pending).count
        else:
            # unsuspend returns plain OpChanges (no count); the pending
            # precheck is the changed count (SPEC Deviation #8)
            col.sched.unsuspend_cards(pending)
            changed = len(pending)
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted', 'bulkSuspend failed (batch reverted): {}'.format(e))

    if not changed:
        # data no-op: pop the empty custom entry so the Undo menu stays clean
        _revert_batch(col, undo_name)
        return {'changed': 0, 'changedIds': [], 'undoEntry': None}
    # changedIds (revision 12, round-3 field feedback: the bulk family reported
    # ids inconsistently — bulkAddTags/bulkUpdateNoteFields returned id lists,
    # the scheduler pair only counts) = the precheck set actually passed to the
    # op, which IS the set the op changes (Deviation #8). In the suspend
    # direction 'changed' stays backend-authoritative, so a (never observed)
    # backend/precheck disagreement would show as changed != len(changedIds).
    return {'changed': changed, 'changedIds': pending, 'undoEntry': undo_name}


def bulk_set_due_date(col, card_ids, days, preserve_suspended=None, dry_run=False,
                     undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_DUE
    if not isinstance(days, str) or not days:
        raise PlusError('invalid_param', 'invalid parameter: days: string like "0" or "1-7" required')
    # pre-validate the backend grammar ("0", "5", "1-7", "3!", "1-7!") BEFORE
    # any undo entry exists: if InvalidInput fired after add_custom_undo_entry,
    # popping the empty entry via col.undo() would push a phantom Redo item
    # (SPEC 16.2 promises the undo stack is left untouched on a bad days string).
    # ASCII digits only: the backend regex accepts unicode digits but its int
    # parse then rejects them, so [0-9] is the true accepted alphabet.
    if not re.fullmatch(r'[0-9]+(?:-[0-9]+)?!?', days):
        raise PlusError('invalid_param', 'invalid parameter: days: {}'.format(days))
    # SPEC 27: put back the suspensions anki's set_due_date clears. Resolved
    # (and type-checked) before any undo entry exists, same as the days grammar.
    preserve = resolve_suspension_flag(preserve_suspended, 'preserveSuspended',
                                       DEFAULT_PRESERVE_SUSPENDED_ON_RESCHEDULE)
    # dryRun is type-checked in the same breath, and for the same reason: a
    # truthy non-boolean ("false", "no", 1) would silently turn a requested
    # reschedule into a zero-write prediction and still answer 200. Same idiom
    # as bulk_replace_in_fields' flag loop (SPEC 15).
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    existing = _existing_cards(col, card_ids)
    if not existing:
        if dry_run:
            return {'wouldChange': 0, 'wouldChangeIds': [], 'wouldUnsuspend': [],
                    'wouldUnbury': [], 'wouldResuspend': [], 'undoEntry': None}
        return {'changed': 0, 'changedIds': [], 'unsuspended': [], 'unburied': [],
                'resuspended': [], 'undoEntry': None}
    ids = [cid for cid, _queue in existing]
    # queues are already in hand from the precheck: remember the cards that
    # were suspended (-1) or buried (-2 sibling, -3 manual) so the RESURRECTION
    # side effect can be reported (revision 12, round-3 field feedback)
    preNegative = [(cid, queue) for cid, queue in existing if queue < 0]

    # dry run (SPEC 15, 27): the precheck above IS the real path's validation,
    # and it is read-only; stop here, before add_custom_undo_entry, so
    # undo_status() stays bit-identical. The 'would' keys are renamed because
    # they are a PREDICTION from the pre-state, not an observation: unsuspended/
    # unburied are re-read from the post-state on a real run, while wouldUnsuspend
    # /wouldUnbury assume anki's measured resurrection behavior holds.
    if dry_run:
        wouldUnsuspend = [cid for cid, queue in preNegative if queue == QUEUE_SUSPENDED]
        return {'wouldChange': len(ids), 'wouldChangeIds': ids,
                'wouldUnsuspend': wouldUnsuspend,
                'wouldUnbury': [cid for cid, queue in preNegative
                                if queue != QUEUE_SUSPENDED],
                'wouldResuspend': list(wouldUnsuspend) if preserve else [],
                'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        col.sched.set_due_date(ids, days)
        col.merge_undo_entries(target)
    except InvalidInput as e:
        # bad days string: the op never ran, pop the empty custom entry
        _revert_batch(col, undo_name)
        raise PlusError('invalid_param', 'invalid parameter: days: {}'.format(e))
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted', 'bulkSetDueDate failed (batch reverted): {}'.format(e))

    # DISCLOSURE (SPEC 16.2, revision 12 — round-3 field feedback): anki's own
    # set_due_date turns every targeted card into a review card, which SILENTLY
    # RESURRECTS suspended and buried ones (measured: 5 cards queue -1 -> queue
    # 2 with no signal of any kind). The revived ids are reported here; the
    # post-state is re-read ONLY for cards whose queue was negative before the
    # op, so the common case costs nothing.
    unsuspended = []
    unburied = []
    for cid, queue in preNegative:
        try:
            after = col.get_card(cid).queue
        except NotFoundError:  # pragma: no cover - handlers are serialized
            continue
        if after >= 0:
            (unsuspended if queue == QUEUE_SUSPENDED else unburied).append(cid)

    # CONTROL (SPEC 27, revision 15): re-suspend exactly the cards this call
    # revived, merged into the SAME undo entry so one Ctrl+Z cannot leave a
    # half-reverted state. Only 'unsuspended' is put back -- a card that was
    # suspended before and stayed suspended never left, and claiming to have
    # re-suspended it would be a lie. Buried cards are deliberately NOT re-
    # buried (Deviation #13b): anki's unbury on reschedule is desirable, and
    # only suspension was asked for. 'resuspended' is re-read from the post-op
    # queues, so it reports what actually IS suspended now, not what was asked.
    resuspended = []
    if preserve and unsuspended:
        try:
            col.sched.suspend_cards(unsuspended)
            col.merge_undo_entries(target)
        except Exception as e:
            if _revert_batch(col, undo_name):
                raise PlusError('batch_reverted',
                                'bulkSetDueDate failed (batch reverted): re-suspend: {}'.format(e))
            # Our entry was no longer on top, so nothing was rolled back: the
            # reschedule (and possibly the re-suspension itself) IS committed.
            # Re-read the queues so the report names the cards actually left
            # in review instead of asserting a revert that did not happen.
            stillLive = []
            for cid in unsuspended:
                try:
                    if col.get_card(cid).queue != QUEUE_SUSPENDED:
                        stillLive.append(cid)
                except Exception:  # pragma: no cover - handlers are serialized
                    continue
            report = {'failedStep': 'resuspend', 'error': str(e), 'reverted': False,
                      'rescheduledStillCommitted': len(ids),
                      'stillUnsuspended': stillLive}
            raise PlusError('internal',
                            'bulkSetDueDate failed (batch NOT reverted): {}'.format(
                                json.dumps(report, separators=(',', ':'))))
        for cid in unsuspended:
            try:
                if col.get_card(cid).queue == QUEUE_SUSPENDED:
                    resuspended.append(cid)
            except NotFoundError:  # pragma: no cover - handlers are serialized
                continue

    # set_due_date returns plain OpChanges (no count); it applies to every
    # existing card regardless of state (SPEC Deviation #8)
    return {'changed': len(ids), 'changedIds': ids, 'unsuspended': unsuspended,
            'unburied': unburied, 'resuspended': resuspended,
            'undoEntry': undo_name}


#
# Deck export (SPEC 17)
#

def export_deck_apkg(col, deck_name, out_path=None, include_scheduling=True,
                     include_media=True, allow_filtered_omission=False):
    if not isinstance(deck_name, str) or not deck_name:
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    if out_path is not None and (not isinstance(out_path, str) or not out_path):
        raise PlusError('invalid_param', 'invalid parameter: outPath: string required')
    if not isinstance(include_scheduling, bool):
        raise PlusError('invalid_param', 'invalid parameter: includeScheduling: boolean required')
    if not isinstance(include_media, bool):
        raise PlusError('invalid_param', 'invalid parameter: includeMedia: boolean required')
    if not isinstance(allow_filtered_omission, bool):
        raise PlusError('invalid_param',
                        'invalid parameter: allowFilteredOmission: boolean required')
    did = col.decks.id_for_name(deck_name)
    if did is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))

    # Fail-closed filtered-deck check (SPEC 29.3, revision 17 — a DELIBERATE
    # behavior change; second flagged set added in the revision-17 fix pass).
    # The backend's deck-scoped gather ships a note iff at least one of its
    # cards has did inside the subtree; a card visiting a filtered deck has
    # did=<filter>. TWO damage classes follow:
    #   1. HOME in scope, sitting in a filtered deck (any filtered deck):
    #      a note whose EVERY such card is in an OUT-of-scope filtered deck
    #      VANISHES from the package, and a partially-filtered note's
    #      filtered card ships with did=<filter> — the importer recreates
    #      the filter as a regular deck and the card arrives scheduling-
    #      reset (both probe-verified; a real class deck nearly shipped
    #      missing 141 cards / 96 notes). Detection is odid-aware: any card
    #      whose HOME deck is in scope while it sits in a filtered deck.
    #   2. HOME OUTSIDE scope, sitting in a filtered deck NESTED INSIDE the
    #      export subtree: the filter's did IS in scope, so the gather ships
    #      those FOREIGN notes — scheduling-reset, into the filter recreated
    #      as a regular deck (behaviorally proven on 25.09.4: filtered child
    #      'EA::Cram' holding a card homed in 'EZ' shipped the EZ note).
    # Read-only card-location selects, explicitly allowed by SPEC 29.3.
    # Exporting a filtered deck ITSELF stays out of this guard's scope: no
    # card's odid ever names a filtered deck (class 1), and the export ROOT
    # is excluded from the class-2 filter list (filtered decks cannot nest,
    # so a filtered root has no children to catch either way).
    scope_list = list(col.decks.deck_and_child_ids(did))
    scope_ids = ','.join(str(int(x)) for x in scope_list)
    filtered_rows = col.db.all(
        'select did, count() from cards where odid != 0 and odid in ({}) '
        'group by did order by did'.format(scope_ids))
    filters_in_scope = [x for x in scope_list
                        if x != did and col.decks.is_filtered(x)]
    foreign_rows = []
    if filters_in_scope:
        foreign_rows = col.db.all(
            'select did, count() from cards where did in ({}) and odid not in '
            '({}) group by did order by did'.format(
                ','.join(str(int(x)) for x in filters_in_scope), scope_ids))
    warnings = []
    if filtered_rows or foreign_rows:
        decks_breakdown = {}
        for filter_did, count in filtered_rows:
            key = col.decks.name(filter_did)
            decks_breakdown[key] = decks_breakdown.get(key, 0) + count
        filtered_count = sum(decks_breakdown.values())
        foreign_breakdown = {}
        for filter_did, count in foreign_rows:
            key = col.decks.name(filter_did)
            foreign_breakdown[key] = foreign_breakdown.get(key, 0) + count
        foreign_count = sum(foreign_breakdown.values())
        # vanish class: notes whose every card is in a filtered deck AND no
        # card keeps a did inside the scope. Cards in IN-scope filters keep
        # an in-scope did, so their notes ship (class 2) and are correctly
        # NOT counted here.
        notes_omitted = 0
        if filtered_rows:
            notes_omitted = col.db.scalar(
                'select count() from (select nid from cards where odid != 0 and '
                'odid in ({0}) and nid not in (select nid from cards where did in '
                '({0})) group by nid)'.format(scope_ids)) or 0
        if not allow_filtered_omission:
            parts = []
            if filtered_rows:
                detail = ', '.join('{}: {}'.format(name, count)
                                   for name, count in sorted(decks_breakdown.items()))
                parts.append(
                    '{} cards whose home deck is inside "{}" are sitting in filtered '
                    'decks ({}); a deck-scoped export silently omits notes whose every '
                    'card is in a filtered deck ({} such notes here) and ships the '
                    'other filtered cards scheduling-reset'.format(
                        filtered_count, col.decks.name(did), detail, notes_omitted))
            if foreign_rows:
                foreign_detail = ', '.join(
                    '{}: {}'.format(name, count)
                    for name, count in sorted(foreign_breakdown.items()))
                parts.append(
                    '{} cards homed OUTSIDE "{}" are sitting in filtered decks '
                    'nested inside it ({}); the export would ship those foreign '
                    'notes scheduling-reset, with their filtered decks recreated '
                    'as regular decks'.format(
                        foreign_count, col.decks.name(did), foreign_detail))
            raise PlusError(
                'cards_in_filtered_decks',
                '{}. Empty the filtered decks first (emptyFilteredDeck) or pass '
                'allowFilteredOmission=true to export anyway'.format(
                    '. '.join(parts)))
        if filtered_rows:
            warnings.append({'code': 'cards_in_filtered_decks',
                             'count': filtered_count,
                             'decks': decks_breakdown,
                             'notesOmitted': notes_omitted})
        if foreign_rows:
            warnings.append({'code': 'foreign_cards_in_scope_filters',
                             'count': foreign_count,
                             'decks': foreign_breakdown})

    if out_path is None:
        # sanitize: unicode word chars, dot, dash survive; '::' and anything
        # else collapse to single dashes
        stem = re.sub(r'[^\w.-]+', '-', deck_name).strip('-.') or 'deck'
        out_path = os.path.join(EXPORT_DEFAULT_DIR, '{}-{}.apkg'.format(
            stem, datetime.date.today().isoformat()))
    else:
        out_path = os.path.expanduser(out_path)
        # outPath must be a FILE path: a directory (or trailing slash) would
        # make splitext see no extension and the collision loop would write a
        # surprise sibling like '<dir>-2' (or a file literally named '-2')
        if os.path.isdir(out_path) or not os.path.basename(out_path):
            raise PlusError(
                'invalid_param',
                'invalid parameter: outPath: is a directory: {}'.format(out_path))
    outDir = os.path.dirname(out_path) or '.'
    if not os.path.isdir(outDir):
        raise PlusError('not_found', 'output directory was not found: {}'.format(outDir))

    # never overwrite: append -2, -3, ... before the extension (race-free:
    # handlers are serialized on the main thread, SPEC 3.1)
    base, ext = os.path.splitext(out_path)
    serial = 2
    while os.path.exists(out_path):
        out_path = '{}-{}{}'.format(base, serial, ext)
        serial += 1

    options = anki.collection.ExportAnkiPackageOptions(
        with_scheduling=include_scheduling,
        # deck presets are NOT exported (matches Anki's own dialog default);
        # importing presets would mutate the receiving collection's config
        with_deck_configs=False,
        with_media=include_media,
        legacy=False,  # modern package format (Anki 2.1.50+)
    )
    notes = col.export_anki_package(out_path=out_path, options=options,
                                    limit=anki.collection.DeckIdLimit(did))
    # 'warnings' is ALWAYS present (revision 17, additive): [] on a clean
    # export, the itemized loss when allowFilteredOmission let one through
    return {'path': out_path, 'sizeBytes': os.path.getsize(out_path),
            'notesExported': notes, 'warnings': warnings}


#
# Deck integrity audit (SPEC 20) — READ-ONLY
#

# anki's own cloze-open marker (rslib cloze regex: lowercase c, digits, '::');
# the balance check counts these opens against '}}' closes per field
_CLOZE_OPEN_RE = re.compile(r'\{\{c\d+::')

# cheap guard before the extract_latex backend call: the three tag pairs the
# backend's latex extractor recognizes
_LATEX_MARKERS = ('[latex]', '[$]', '[$$]')


def _media_refs_in_field(media_regexps, text):
    """Filenames referenced by one field's raw HTML, in match order.

    Mirrors anki's MediaManager.files_in_str body (same regexps object, same
    remote-scheme exclusion) MINUS its render_latex step — render_latex can
    WRITE generated latex images into the media folder, which a read-only
    action must never do. Latex handling is done separately with the pure
    backend extract_latex where needed (orphan scan only, SPEC 20).
    """
    files = []
    if '<' not in text and '[' not in text:
        # every media regexp needs one of the two (fast path, same result)
        return files
    for reg in media_regexps:
        for match in re.finditer(reg, text):
            fname = match.group('fname')
            if not re.match('(https?|ftp)://', fname.lower()):
                files.append(fname)
    return files


def _nfc(name):
    # media filename comparisons are NFC-normalized on both sides: Anki stores
    # NFC on macOS, but Finder-copied files can sit on disk as NFD
    return unicodedata.normalize('NFC', name)


def _media_dir_files(col):
    """Set of NFC-normalized plain-file names in the collection media dir."""
    mediaDir = col.media.dir()
    return {_nfc(entry) for entry in os.listdir(mediaDir)
            if os.path.isfile(os.path.join(mediaDir, entry))}


def _cloze_numbers(col, field_values):
    """Cloze ordinals present in the given field strings, via anki's own
    backend parser (the exact code card generation uses). Pure: the minimal
    proto never touches the collection."""
    if not any('{{c' in value for value in field_values):
        return []
    return list(col._backend.cloze_numbers_in_note(
        anki.notes_pb2.Note(fields=list(field_values))))


def _integrity_scan(col, nids, mediaFiles):
    """The four note-level audits of SPEC 20 over the given note ids:
    (missingMedia, unbalancedCloze, clozeCardMismatch, clozeNotesWithoutCloze).
    Shared by checkDeckIntegrity (deck scope) and the SPEC 37 collection
    doctor (any scope). Read-only note/card selects."""
    modelCache = {}  # mid -> (fieldNames, isCloze) ; None for a missing model
    missingMedia = []
    unbalancedCloze = []
    clozeNotes = []  # (nid, expectedOrds)

    for start in range(0, len(nids), SQL_IN_CHUNK):
        chunk = nids[start:start + SQL_IN_CHUNK]
        placeholders = ','.join('?' * len(chunk))
        for nid, mid, flds in col.db.all(
                'select id, mid, flds from notes where id in ({}) order by id'.format(placeholders),
                *chunk):
            cached = modelCache.get(mid)
            if cached is None and mid not in modelCache:
                model = col.models.get(mid)
                cached = None if model is None else (
                    [fld['name'] for fld in model['flds']],
                    model['type'] == anki.consts.MODEL_CLOZE)
                modelCache[mid] = cached
            values = flds.split('\x1f')
            if cached is not None:
                fieldNames, isCloze = cached
            else:
                # orphaned mid (corrupt collection): index-named fallback
                fieldNames, isCloze = [], False
            for i, value in enumerate(values):
                name = fieldNames[i] if i < len(fieldNames) else '<field {}>'.format(i + 1)
                seen = set()
                for fname in _media_refs_in_field(col.media.regexps, value):
                    normalized = _nfc(fname)
                    if normalized not in mediaFiles and normalized not in seen:
                        seen.add(normalized)
                        missingMedia.append({'noteId': nid, 'field': name,
                                             'filename': fname})
                opens = len(_CLOZE_OPEN_RE.findall(value))
                closes = value.count('}}')
                if opens != closes:
                    unbalancedCloze.append({'noteId': nid, 'field': name})
            if isCloze:
                numbers = _cloze_numbers(col, values)
                # c0 is annotation-only (generates no card, SPEC 5)
                expectedOrds = sorted({n - 1 for n in numbers if n >= 1})
                clozeNotes.append((nid, expectedOrds))

    # one chunked read of the cloze notes' existing card ordinals
    clozeCardMismatch = []
    clozeNotesWithoutCloze = []
    if clozeNotes:
        ordsByNid = {}
        clozeNids = [nid for nid, _expected in clozeNotes]
        for start in range(0, len(clozeNids), SQL_IN_CHUNK):
            chunk = clozeNids[start:start + SQL_IN_CHUNK]
            placeholders = ','.join('?' * len(chunk))
            for nid, ord_ in col.db.all(
                    'select nid, ord from cards where nid in ({}) order by nid, ord'.format(placeholders),
                    *chunk):
                ordsByNid.setdefault(nid, []).append(ord_)
        for nid, expectedOrds in clozeNotes:
            actualOrds = ordsByNid.get(nid, [])
            if not expectedOrds:
                # zero effective cloze numbers (no markers / c0-only /
                # uppercase-C only): anki's own card generation creates and
                # KEEPS a placeholder card ord 0 for such a note (rslib
                # cardgen ensure-not-empty rule; Empty Cards keeps it too),
                # so [] vs [0] is anki's maintained state, not drift. Still
                # an authoring smell — surfaced in clozeNotesWithoutCloze.
                clozeNotesWithoutCloze.append(nid)
                if actualOrds == [0]:
                    continue
            if expectedOrds != actualOrds:
                clozeCardMismatch.append({'noteId': nid,
                                          'expectedOrds': expectedOrds,
                                          'actualOrds': actualOrds})
    return missingMedia, unbalancedCloze, clozeCardMismatch, clozeNotesWithoutCloze


def _unused_media_names(col, mediaFiles):
    """Sorted media-folder names no note field and no notetype template/CSS
    references (SPEC 20's orphan rule, shared with SPEC 37). COLLECTION-WIDE
    by nature. Leading-underscore files (static-use convention) and dotfiles
    are never reported."""
    referenced = set()
    svgByMid = {}
    for mid, flds in col.db.all('select mid, flds from notes'):
        svg = svgByMid.get(mid)
        if svg is None:
            model = col.models.get(mid)
            svg = svgByMid[mid] = bool(model.get('latexsvg', False)) if model else False
        for value in flds.split('\x1f'):
            if any(marker in value for marker in _LATEX_MARKERS):
                # pure backend text transform (verified: writes nothing):
                # maps latex tags to their generated image filenames so a
                # rendered latex png is never reported as an orphan — the
                # exact transform files_in_str applies, minus its
                # image-generation side effect
                value = col._backend.extract_latex(
                    text=value, svg=svg, expand_clozes=True).text
            for fname in _media_refs_in_field(col.media.regexps, value):
                referenced.add(_nfc(fname))
    for model in col.models.all():
        # template/CSS-referenced static media, via anki's own extractor
        for fname in col.media.extract_static_media_files(model['id']):
            referenced.add(_nfc(fname))
    # leading-underscore files are static-use by Anki convention (never
    # reported unused by Anki's own media check); dotfiles are junk like
    # .DS_Store, not media
    candidates = [fname for fname in mediaFiles - referenced
                  if not fname.startswith('_') and not fname.startswith('.')]
    # Safety net (rev 24 review): the strict regex pass above misses
    # references Anki's own media check counts as used (HTML-escaped names,
    # case differences on a case-insensitive disk, <video>/data-src, tags
    # split across lines). A name that appears ANYWHERE in note fields,
    # templates or CSS, loosely matched, is treated as used: erring toward
    # "used" can only leave a stray file behind, never break a card.
    mentioned = _loosely_mentioned(col, candidates)
    return sorted(fname for fname in candidates if fname not in mentioned)


# a filename-shaped token: no quote/bracket/space/separator chars, ending in
# a dotted extension (the split also drops path prefixes such as a/b/x.png)
_LOOSE_TOKEN = re.compile(
    r'[^\s"\'<>=()\[\]:,;\x1f/\\]+\.[^\W_]{1,8}(?![^\W_])')


def _loose(text):
    return unicodedata.normalize(
        'NFC', html.unescape(urllib.parse.unquote(text))).casefold()


def _loosely_mentioned(col, candidates):
    """Subset of `candidates` whose loosely-normalized name (URL-unquoted,
    HTML-unescaped, NFC, casefolded) occurs in any note field, template or
    CSS: as a whole filename token, or as a plain substring when the name
    has characters the token pattern can't carry (spaces, brackets)."""
    if not candidates:
        return set()
    chunks = [flds for (flds,) in col.db.execute('select flds from notes')]
    for model in col.models.all():
        chunks.append(model.get('css') or '')
        for tmpl in model.get('tmpls') or []:
            chunks.append(tmpl.get('qfmt') or '')
            chunks.append(tmpl.get('afmt') or '')
    text = _loose('\x1f'.join(chunks))
    tokens = set(_LOOSE_TOKEN.findall(text))
    hit = set()
    for name in candidates:
        key = _loose(name)
        if _LOOSE_TOKEN.fullmatch(key):
            if key in tokens:
                hit.add(name)
        elif key in text:
            hit.add(name)
    return hit


def check_deck_integrity(col, deck_name, include_orphan_media=False,
                         orphan_media_limit=ORPHAN_MEDIA_DEFAULT_LIMIT):
    if not isinstance(deck_name, str) or not deck_name:
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    if not isinstance(include_orphan_media, bool):
        raise PlusError('invalid_param', 'invalid parameter: includeOrphanMedia: boolean required')
    if isinstance(orphan_media_limit, bool) or not isinstance(orphan_media_limit, int) \
            or orphan_media_limit < 0:
        raise PlusError('invalid_param', 'invalid parameter: orphanMediaLimit: int >= 0 required')
    did = col.decks.id_for_name(deck_name)
    if did is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))

    # scope: notes with ANY card homed in the deck or its subdecks (odid =
    # home deck for cards currently in a filtered deck — same semantics as
    # queryRevlog's deck filter). Read-only note/card location selects.
    dids = sorted(set(col.decks.deck_and_child_ids(did)))
    nids = col.db.list(
        'select distinct nid from cards where (case when odid != 0 then odid '
        'else did end) in ({}) order by nid'.format(','.join('?' * len(dids))),
        *dids)

    mediaFiles = _media_dir_files(col)
    missingMedia, unbalancedCloze, clozeCardMismatch, clozeNotesWithoutCloze = \
        _integrity_scan(col, nids, mediaFiles)

    orphanMedia = None
    orphanMediaCount = None
    orphanMediaTruncated = False
    if include_orphan_media:
        # COLLECTION-WIDE by nature: a file unreferenced by this deck may be
        # used by any other note or notetype template, so orphan status can
        # only be decided against every reference in the collection.
        orphanMedia = _unused_media_names(col, mediaFiles)
        # revision 12 (round-3 field feedback): the uncapped array measured
        # 1,659,713 B / 37,243 entries on a real collection and, sitting beside
        # four DECK-scoped arrays, read as "this deck has 37,243 orphans". The
        # count is now always reported, the array is capped, and the key names
        # its scope. orphanMediaLimit=0 = count only.
        orphanMediaCount = len(orphanMedia)
        orphanMediaTruncated = orphanMediaCount > orphan_media_limit
        if orphanMediaTruncated:
            orphanMedia = orphanMedia[:orphan_media_limit]

    return {'missingMedia': missingMedia,
            'unbalancedCloze': unbalancedCloze,
            'clozeCardMismatch': clozeCardMismatch,
            'clozeNotesWithoutCloze': clozeNotesWithoutCloze,
            # NOT deck-scoped, unlike every list above it — the name says so
            # (renamed from 'orphanMedia', revision 12; DELIBERATE BREAKING
            # CHANGE, the old key was one day old)
            'orphanMediaCollectionWide': orphanMedia,
            'orphanMediaCount': orphanMediaCount,
            'orphanMediaTruncated': orphanMediaTruncated,
            'notesChecked': len(nids)}


#
# Bulk field replace (SPEC 21)
#

def bulk_replace_in_fields(col, query=None, note_ids=None, field=None,
                           find=None, replace=None, is_regex=False,
                           case_sensitive=True, dry_run=False, atomic=True,
                           max_preview=20, undo_label=None):
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_REPLACE
    if (query is None) == (note_ids is None):
        raise PlusError('invalid_param', 'invalid parameter: query: exactly one of query or noteIds required')
    if query is not None and not isinstance(query, str):
        raise PlusError('invalid_param', 'invalid parameter: query: string required')
    if note_ids is not None and (not isinstance(note_ids, list) or not all(
            isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids)):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')
    if not isinstance(field, str) or not field:
        raise PlusError('invalid_param', 'invalid parameter: field: string required')
    # an empty find would match between every character (regex and literal
    # alike) and inject `replace` everywhere: never meaningful, always a bug
    if not isinstance(find, str) or not find:
        raise PlusError('invalid_param', 'invalid parameter: find: non-empty string required')
    if not isinstance(replace, str):
        raise PlusError('invalid_param', 'invalid parameter: replace: string required')
    for flagName, flagValue in (('isRegex', is_regex), ('caseSensitive', case_sensitive),
                                ('dryRun', dry_run), ('atomic', atomic)):
        if not isinstance(flagValue, bool):
            raise PlusError('invalid_param', 'invalid parameter: {}: boolean required'.format(flagName))
    if isinstance(max_preview, bool) or not isinstance(max_preview, int) or max_preview < 0:
        raise PlusError('invalid_param', 'invalid parameter: maxPreview: int >= 0 required')

    flags = 0 if case_sensitive else re.IGNORECASE
    if is_regex:
        # python re semantics; no backtracking-bomb protection (SPEC 21) —
        # a pathological pattern can hang the single-threaded server
        try:
            pattern = re.compile(find, flags)
        except re.error as e:
            raise PlusError('invalid_param', 'invalid parameter: find: invalid regex: {}'.format(e))
        repl = replace  # re template: backrefs like \1 / \g<name> expand
    else:
        pattern = re.compile(re.escape(find), flags)
        repl = lambda match: replace  # callable: inserted literally, no \-escape parsing

    if query is not None:
        try:
            # ascending noteId, deterministic (notesSlim precedent, SPEC 13)
            ids = sorted(col.find_notes(query, order=False))
        except SearchError as e:
            raise PlusError('invalid_param', 'invalid parameter: query: {}'.format(e))
    else:
        # dedupe, first occurrence wins (cropImage precedent): processing one
        # note twice in a batch would re-match against its own replacement
        ids = list(dict.fromkeys(note_ids))

    # compute pass — read-only; shared by the dry and real paths by
    # construction (SPEC 15 anti-drift rule)
    changed_ids = []
    unchanged = []
    skipped = []
    preview = []
    pending = []  # (ankiNote, newValue)
    matchesTotal = 0
    for nid in ids:
        try:
            ankiNote = col.get_note(nid)
        except NotFoundError:
            skipped.append({'noteId': nid, 'reason': 'note was not found: {}'.format(nid)})
            continue
        if field not in ankiNote:
            skipped.append({'noteId': nid, 'reason': 'field was not found in note: {}'.format(field)})
            continue
        before = ankiNote[field]
        try:
            after, count = pattern.subn(repl, before)
        except re.error as e:
            # bad regex replacement template (e.g. \9 with one group); raises
            # on the first match, before any write in this batch
            raise PlusError('invalid_param', 'invalid parameter: replace: {}'.format(e))
        matchesTotal += count
        if count == 0 or after == before:
            # nothing matched, or every match replaced itself byte-identically:
            # not written (shared no-op rule, SPEC 4.2/4.3)
            unchanged.append(nid)
            continue
        changed_ids.append(nid)
        if dry_run and len(preview) < max_preview:
            preview.append({'noteId': nid, 'before': before, 'after': after})
        if not dry_run:
            pending.append((ankiNote, after))

    if dry_run:
        return {'wouldChange': changed_ids, 'matchesTotal': matchesTotal,
                'unchanged': unchanged, 'skipped': skipped,
                'preview': preview,
                'previewTruncated': len(changed_ids) > len(preview),
                'undoEntry': None}

    # write pass. Preservation snapshot first (SPEC 31.2): only the cards of
    # the notes about to be written — `pending` is already deduplicated.
    snapshot = {}
    for pendingNote, _newValue in pending:
        for cid, cardQueue, cardDue, cardIvl in col.db.all(
                'select id, queue, due, ivl from cards where nid = ?', pendingNote.id):
            snapshot.setdefault(cid, (cardQueue, cardDue, cardIvl))
    changed = []
    target = None
    for ankiNote, after in pending:
        try:
            ankiNote[field] = after
            if target is None:
                target = col.add_custom_undo_entry(undo_name)
            col.update_note(ankiNote)
            col.merge_undo_entries(target)
            changed.append(ankiNote.id)
        except Exception as e:
            if atomic:
                _revert_batch(col, undo_name)
                report = {'failedNoteId': ankiNote.id, 'error': str(e),
                          'changedBeforeRevert': len(changed), 'skipped': skipped}
                raise PlusError('batch_reverted', 'bulkReplaceInFields failed (batch reverted): {}'.format(
                    json.dumps(report, separators=(',', ':'))))
            skipped.append({'noteId': ankiNote.id, 'reason': str(e)})

    _pop_empty_undo(col, target, changed, undo_name)
    # SPEC 31.2: additive, ALWAYS present on the real response
    suspensionPreserved, schedulingPreserved = _preservation_post_check(col, snapshot)
    return {'changed': changed, 'matchesTotal': matchesTotal,
            'unchanged': unchanged, 'skipped': skipped,
            'suspensionPreserved': suspensionPreserved,
            'schedulingPreserved': schedulingPreserved,
            'undoEntry': undo_name if changed else None}


#
# Undo stack read (SPEC 26)
#

def undo_status(col):
    """Read anki's undo stack (SPEC 26). Pure read: get_undo_status is a
    backend RPC, no write, no stack change.

    Rationale (round-3 field feedback): every write action REPORTS the undo
    entry name it set, but a caller had no way to OBSERVE the stack, so the
    undoEntry contract could only be taken on trust (the reporter resorted to
    driving Anki's menu bar with AppleScript and was blocked by assistive-
    access permissions).

    Reads col._backend.get_undo_status() DIRECTLY rather than the
    col.undo_status() wrapper (round-3 review fix). The wrapper is
    `self._check_backend_undo_status() or UndoStatus()`
    (SP/anki/collection.py:1033-1035), and _check_backend_undo_status
    (:1080-1086) returns None whenever BOTH undo and redo are empty — so the
    wrapper hands back a synthesized default proto whose last_step is 0. That
    silently broke the monotonicity this action exists to provide: measured
    on a scratch collection, col.fix_integrity() (Check Database) left
    _backend.get_undo_status() == ('', '', 1) while col.undo_status()
    reported last_step 0. col.decks.add_config() and col.mod_schema() clear
    the stack the same way. The backend call returns the identical
    undo/redo strings plus the TRUE counter, and is read-only (verified
    stable across repeated calls); core.py already reaches for _backend the
    same way for html_to_text_line, extract_latex and cloze_numbers_in_note.

    UndoStatus is the collection_pb2 proto with str 'undo'/'redo' and uint32
    'last_step'. Empty strings mean "nothing to undo/redo" (never None, never
    a raise, probe-verified on a fresh collection) and are normalized to null.
    lastStep is anki's monotonic step counter: it advances on every undoable
    operation, so a caller can prove a call created a new entry (or, for the
    documented always-writes case in §16.2, that a byte-identical repeat
    still did). Note that lastStep is monotonic within a session but is NOT
    reset-proof: clearing the stack keeps the counter, it does not rewind it.
    """
    status = col._backend.get_undo_status()
    return {'undo': status.undo or None,
            'redo': status.redo or None,
            'lastStep': status.last_step}


#
# Round-4 maintenance actions (SPEC 28): renameDeck, bulkSetFlag, renameTag
#

def rename_deck(col, old_name, new_name, dry_run=False, undo_label=None):
    """Rename a deck IN PLACE — the whole subtree follows (SPEC 28.1).

    The one-call answer to the create/changeDeck/deleteDecks workaround,
    which silently loses every subdeck's options-preset assignment (cards
    are scheduled by their deck's preset, so a forgotten preset re-point
    changes scheduling with no error), plus per-deck description and
    collapse state. col.decks.rename moves the prefix and every descendant
    in one backend op; deck ids are STABLE across it, so presets/desc/
    collapse survive by construction — and configPreserved re-checks that
    from the post-op decks anyway, because the response reports what
    HAPPENED, not what the mechanism implies.

    Deliberately stricter than the backend on collisions: anki's rename
    silently auto-renames an occupied target ('Occupied' -> 'Occupied+');
    this action refuses with [duplicate] instead, on the dry path too.
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_RENAME_DECK
    if not isinstance(old_name, str) or not old_name:
        raise PlusError('invalid_param', 'invalid parameter: oldName: string required')
    if not isinstance(new_name, str) or not new_name:
        raise PlusError('invalid_param', 'invalid parameter: newName: string required')
    # newName strictness (revision-17 fix pass): the backend normalizes deck
    # names on write — components stripped of surrounding whitespace, empty
    # components filled with 'blank' (probe-verified: 'P3A2 ' lands 'P3A2',
    # 'P3B2::' lands 'P3B2::blank') — which would make the dry-run's string-
    # math prediction diverge from what the real call lands (§15). Refuse
    # un-normalized input up front, on both paths, matching this action's
    # stricter-than-backend stance rather than predicting one name and
    # writing another. oldName stays lenient: id_for_name resolves it against
    # the stored (already normalized) spellings.
    if any(not comp or comp != comp.strip() for comp in new_name.split('::')):
        raise PlusError(
            'invalid_param',
            'invalid parameter: newName: every "::" component must be non-empty '
            'with no leading/trailing whitespace: {!r}'.format(new_name))
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    did = col.decks.id_for_name(old_name)
    if did is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(old_name))

    # pre-op subtree snapshot: (stored spelling, id), root included, in the
    # backend's name-sorted parent-first order. Suffixes are computed against
    # the STORED root spelling, never the request's (id_for_name matched it
    # case-insensitively).
    subtree = list(col.decks.deck_and_child_name_ids(did))
    root_name = next(name for name, deck_id in subtree if deck_id == did)

    if new_name == root_name:
        # byte-identical rename: data no-op — nothing written, undo untouched
        # (a case-only respelling is NOT this: it is a real rename)
        if dry_run:
            return {'wouldRename': [], 'configWillBePreserved': True,
                    'cardsAffected': 0, 'undoEntry': None}
        return {'renamed': [], 'configPreserved': True, 'cardsAffected': 0,
                'undoEntry': None}

    predicted = [{'from': name, 'to': new_name + name[len(root_name):]}
                 for name, _deck_id in subtree]
    # occupied-name refusal (tightened in the revision-17 fix pass): a
    # predicted target may resolve ONLY to its own pair's deck — that is the
    # deck itself under a case-only respelling (id_for_name matches case-
    # insensitively). ANY other hit is refused, in-subtree hits included:
    # renaming 'A' onto its own child 'A::B' would otherwise ride the
    # backend's silent ensure-unique auto-'+' ('A::B+'), diverging from the
    # dry-run prediction. Clean self-nesting ('A' -> 'A::B' with no existing
    # 'A::B') stays legal — every predicted target resolves to None and the
    # backend recreates missing parents. subtree and predicted are index-
    # aligned by construction.
    for (_name, deck_id), pair in zip(subtree, predicted):
        taken = col.decks.id_for_name(pair['to'])
        if taken is not None and taken != deck_id:
            raise PlusError('duplicate', 'deck already exists: {}'.format(pair['to']))

    # cards homed in OR currently visiting the subtree (odid-aware count via
    # the decks API): a card sitting in a filtered deck keeps its HOME here,
    # and that home's name is what this call changes
    cards_affected = col.decks.card_count(did, include_subdecks=True)

    if dry_run:
        # configWillBePreserved (SPEC 31.4): a STATIC contract statement,
        # always true — preset/description/collapse survival is a property of
        # the in-place rename path itself (deck ids are stable across it),
        # NOT a post-check. The real run's configPreserved is the post-check;
        # this key exists so the dry response states the same decision.
        return {'wouldRename': predicted, 'configWillBePreserved': True,
                'cardsAffected': cards_affected, 'undoEntry': None}

    pre_conf = {}
    for _name, deck_id in subtree:
        deck = col.decks.get(deck_id, default=False)
        if deck is not None and 'conf' in deck:
            # filtered decks carry no 'conf' (embedded config); skipping them
            # here makes the post-check compare None == None for them
            pre_conf[deck_id] = deck['conf']

    target = col.add_custom_undo_entry(undo_name)
    try:
        col.decks.rename(did, new_name)
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'renameDeck failed (batch reverted): {}'.format(e))

    # POST-CHECK, not assumption: ids are stable across a rename, so re-read
    # every subtree member by id for the name that actually landed and the
    # options-preset id that actually survived.
    renamed = []
    config_preserved = True
    for name, deck_id in subtree:
        deck = col.decks.get(deck_id, default=False)
        if deck is None:  # pragma: no cover - handlers are serialized
            config_preserved = False
            continue
        renamed.append({'from': name, 'to': deck['name']})
        if pre_conf.get(deck_id) != deck.get('conf'):
            config_preserved = False

    return {'renamed': renamed, 'configPreserved': config_preserved,
            'cardsAffected': cards_affected, 'undoEntry': undo_name}


def bulk_set_flag(col, card_ids, flag, dry_run=False, undo_label=None):
    """Set or clear (flag 0) the colored flag on many cards (SPEC 28.2).

    The sanctioned route for the flag-inbox workflow: a human flags cards in
    review, an agent fixes them and finally CLEARS the flag. Stock's only
    path is setSpecificValueOfCard, which clobbers the whole flags byte and
    creates no undo entry; col.set_user_flag_for_cards writes only the
    user-flag bits and undoes cleanly.
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_BULK_FLAG
    if isinstance(flag, bool) or not isinstance(flag, int) or not 0 <= flag <= 7:
        raise PlusError('invalid_param', 'invalid parameter: flag: integer 0-7 required')
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    if not isinstance(card_ids, list) or not all(
            isinstance(cid, int) and not isinstance(cid, bool) for cid in card_ids):
        raise PlusError('invalid_param', 'invalid parameter: cardIds: ints required')
    # dedupe (first occurrence wins) + drop unknown ids + read the REAL
    # current flag — the same precheck contract as the scheduler pair
    # (SPEC 16 / Deviation #8); Card.user_flag() is flags & 0b111
    existing = []
    for cid in dict.fromkeys(card_ids):
        try:
            existing.append((cid, col.get_card(cid).user_flag()))
        except NotFoundError:
            continue
    pending = [cid for cid, current in existing if current != flag]
    unchanged = [cid for cid, current in existing if current == flag]

    # dry run (SPEC 15): the precheck above IS the real path's validation and
    # it is read-only; stop before add_custom_undo_entry so undo_status()
    # stays bit-identical
    if dry_run:
        return {'wouldUpdate': pending, 'unchanged': unchanged, 'undoEntry': None}
    if not pending:
        # data no-op: every requested card already carries the flag
        return {'updated': [], 'unchanged': unchanged, 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        # OpChangesWithCount: the backend no-op-detects on its own, so count
        # is the cards actually changed
        changed = col.set_user_flag_for_cards(flag, pending).count
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'bulkSetFlag failed (batch reverted): {}'.format(e))

    if changed == len(pending):
        updated = pending
    else:
        # backend disagreed with the precheck (never observed): re-read and
        # report the cards that really carry the flag NOW, not the ask
        updated = []
        for cid in pending:
            try:
                if col.get_card(cid).user_flag() == flag:
                    updated.append(cid)
            except NotFoundError:  # pragma: no cover - handlers are serialized
                continue
    if changed == 0 and not updated:
        # the op wrote nothing after all: pop the empty custom entry so the
        # Undo menu matches undoEntry null (Deviation #7)
        _revert_batch(col, undo_name)
        return {'updated': [], 'unchanged': unchanged, 'undoEntry': None}
    return {'updated': updated, 'unchanged': unchanged, 'undoEntry': undo_name}


def _validate_single_tag(value, name):
    if not isinstance(value, str) or not value:
        raise PlusError('invalid_param',
                        'invalid parameter: {}: string required'.format(name))
    # anki splits tags on whitespace (U+3000 included, tags.split), so a
    # spacey value can never name one stored tag; the backend would also
    # reject a spacey replacement with InvalidInput — refuse both up front,
    # before any undo entry exists
    if value.replace('\u3000', ' ').split() != [value]:
        raise PlusError('invalid_param',
                        'invalid parameter: {}: a single tag (no spaces) required'.format(name))


def _tag_subtree_cut(stored, old_fold):
    """Index of the '::' where old_fold's spelling ends inside stored, else
    None. Candidate cuts are only stored's own '::' separators, so the slice
    stays exact even if casefolding changed the prefix's LENGTH (the 'ß' ->
    'ss' family) — the caller never slices by len(old_tag) blindly."""
    for match in re.finditer('::', stored):
        if stored[:match.start()].casefold() == old_fold:
            return match.start()
    return None


def rename_tag(col, old_tag, new_tag, dry_run=False, undo_label=None):
    """Segment-aware tag rename/move via anki's own op (SPEC 28.3).

    col.tags.rename rewrites the tag AND its '::' children and matches whole
    segments, so lab1 -> lab01 rewrites lab1::pass1 but never lab10. Stock
    replaceTagsInAllNotes is exact-whole-tag (it would not corrupt lab10
    either) but it STRANDS the children and writes per note with
    skip_undo_entry — no undo at all; this is the subtree-aware, undoable
    replacement.

    Preview honesty: the backend matches with rust unicase; the preview
    mirrors it with str.casefold(), the closest python equivalent (same
    documented approximation as canonify_tags). The REAL run's tagsRewritten
    is re-read from the post-op registry, so what it says is what happened.
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_RENAME_TAG
    _validate_single_tag(old_tag, 'oldTag')
    _validate_single_tag(new_tag, 'newTag')
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')

    registry = col.tags.all()
    old_fold = old_tag.casefold()
    pairs = []
    for stored in registry:
        stored_fold = stored.casefold()
        if stored_fold == old_fold:
            pairs.append({'from': stored, 'to': new_tag})
        elif stored_fold.startswith(old_fold + '::'):
            cut = _tag_subtree_cut(stored, old_fold)
            if cut is not None:
                pairs.append({'from': stored, 'to': new_tag + stored[cut:]})
    if not pairs:
        # a named top-level target, like deckName: raise, never succeed-empty
        # (the classic silent failure is a typo'd oldTag "renaming" nothing)
        raise PlusError('not_found', 'tag was not found: {}'.format(old_tag))

    # collision disclosure: targets that already exist OUTSIDE the renamed
    # set mean the rename MERGES trees (backend behavior, deliberate)
    from_folds = {pair['from'].casefold() for pair in pairs}
    registry_by_fold = {}
    for stored in registry:
        registry_by_fold.setdefault(stored.casefold(), stored)
    merged = []
    for pair in pairs:
        existing = registry_by_fold.get(pair['to'].casefold())
        if existing is not None and existing.casefold() not in from_folds \
                and existing not in merged:
            merged.append(existing)

    if new_tag == old_tag:
        # byte-identical: data no-op — nothing written, undo untouched
        # (a case-only respelling is NOT this: it is a real rename)
        if dry_run:
            return {'notesUpdated': 0, 'wouldRewrite': [], 'merged': [],
                    'undoEntry': None}
        return {'notesUpdated': 0, 'tagsRewritten': [], 'merged': [],
                'undoEntry': None}

    # registered-but-unused gate (probe-verified): the backend renames only
    # NOTE-CARRIED tags — when every match is a registry-only ghost (a tag
    # whose notes were deleted), rename_tags writes nothing and leaves the
    # registry as-is. Detect that BEFORE any undo entry exists with anki's
    # own search (its writer escapes hostile tag names, its matcher is the
    # same unicase engine the rename op uses; 'tag:X' matches X and X::*):
    # popping an empty custom entry afterwards would push a phantom Redo
    # item (the §16.2 hazard). Applied to the dry path too, so dry and real
    # agree that nothing would be rewritten.
    carrying = col.find_notes(col.build_search_string(
            anki.collection.SearchNode(tag=old_tag)))
    if not carrying:
        if dry_run:
            return {'notesUpdated': 0, 'wouldRewrite': [], 'merged': merged,
                    'undoEntry': None}
        return {'notesUpdated': 0, 'tagsRewritten': [], 'merged': merged,
                'undoEntry': None}

    if dry_run:
        # dry notesUpdated (SPEC 31.4): countable WITHOUT writing — the count
        # of notes carrying the affected tags, from the same anki-native tag
        # search the ghost gate just ran ('tag:X' matches X and X::*). A
        # prediction of the real run's backend changed-note count; unicase vs
        # casefold drift is the only way they can differ (the same documented
        # approximation wouldRewrite already carries).
        return {'notesUpdated': len(carrying), 'wouldRewrite': pairs,
                'merged': merged, 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        # OpChangesWithCount: the backend's own changed-NOTE count
        notes_updated = col.tags.rename(old_tag, new_tag).count
        col.merge_undo_entries(target)
    except InvalidInput as e:
        # backstop for grammar drift only — the space rule is pre-validated
        _revert_batch(col, undo_name)
        raise PlusError('invalid_param', 'invalid parameter: newTag: {}'.format(e))
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'renameTag failed (batch reverted): {}'.format(e))

    # observation, not echo: re-read the registry so the report carries the
    # spellings that actually landed (a merge keeps the EXISTING spelling)
    post_registry = col.tags.all()
    post_exact = set(post_registry)
    post_by_fold = {}
    for stored in post_registry:
        post_by_fold.setdefault(stored.casefold(), stored)
    rewritten = []
    for pair in pairs:
        landed = post_by_fold.get(pair['to'].casefold())
        if landed is not None and pair['from'] not in post_exact:
            rewritten.append({'from': pair['from'], 'to': landed})

    if notes_updated == 0 and not rewritten:
        # the backend matched nothing the casefold preview thought it would
        # (unicase drift): pop the empty entry, report the no-write truth
        _revert_batch(col, undo_name)
        return {'notesUpdated': 0, 'tagsRewritten': [], 'merged': merged,
                'undoEntry': None}
    return {'notesUpdated': notes_updated, 'tagsRewritten': rewritten,
            'merged': merged, 'undoEntry': undo_name}


#
# Round-4 filtered-deck safety (SPEC 29) and empty cards (SPEC 30)
#

def _filtered_home_breakdown(col, rows):
    """{home deck name: count} from (odid, count) rows, name-aggregated.

    Deck names are unique so aggregation only matters for the damage case:
    a dangling odid renders as anki's own '[no deck]' label, and two of
    those must not clobber each other."""
    breakdown = {}
    for odid, count in rows:
        key = col.decks.name(odid)
        breakdown[key] = breakdown.get(key, 0) + count
    return breakdown


def filtered_deck_report(col, deck_name=None):
    """Read-only census of filtered decks (SPEC 29.1).

    The pre-export probe: exportDeckApkg's package gather follows cards'
    CURRENT did, so cards visiting a filtered deck are omitted or shipped
    damaged (see export_deck_apkg). This report answers 'which filtered
    decks hold whose cards right now' — unscoped for the whole collection,
    or scoped to one home subtree, where its totalCards equals the HOME-side
    count the export's fail-closed check trips on (the export check also
    flags foreign-homed cards sitting in filters nested inside the scope,
    which a home-scoped report does not count — the unscoped rows show
    them). Card-location selects are read-only and explicitly allowed by
    SPEC 29.1.
    """
    if deck_name is not None and (not isinstance(deck_name, str) or not deck_name):
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    filters = sorted((deck['name'], deck['id'])
                     for deck in col.decks.all() if deck.get('dyn'))
    scope_ids = None
    if deck_name is not None:
        did = col.decks.id_for_name(deck_name)
        if did is None:
            raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
        if col.decks.is_filtered(did):
            # a filtered deck has no children and never appears in odid, so
            # subtree-scoping it would report nothing; the useful reading of
            # 'scope this report to deck X' when X IS a filter is X's own row
            filters = [(name, fid) for name, fid in filters if fid == did]
        else:
            scope_ids = ','.join(str(int(x))
                                 for x in col.decks.deck_and_child_ids(did))

    rows = []
    total = 0
    for name, filter_did in filters:
        if scope_ids is None:
            breakdown_rows = col.db.all(
                'select odid, count() from cards where did = ? group by odid',
                filter_did)
        else:
            breakdown_rows = col.db.all(
                'select odid, count() from cards where did = ? and odid in ({}) '
                'group by odid'.format(scope_ids), filter_did)
        breakdown = _filtered_home_breakdown(col, breakdown_rows)
        count = sum(breakdown.values())
        if scope_ids is not None and count == 0:
            # scoped mode reports exposure, not existence: a filter holding
            # none of the scoped deck's cards is noise there (unscoped mode
            # keeps empty filters — their existence is the information)
            continue
        rows.append({'filteredDeck': name, 'filteredDeckId': filter_did,
                     'cardCount': count, 'homeDecks': breakdown})
        total += count
    return {'filteredDecks': rows, 'totalCards': total}


def empty_filtered_deck(col, deck_name=None, deck_id=None, dry_run=False,
                        undo_label=None):
    """Send every card in ONE filtered deck home (SPEC 29.2).

    The API equivalent of the filtered deck's own Empty action
    (col.sched.empty_filtered_deck): cards return to did=odid, odid=0,
    scheduling intact. This is the remediation step the export refusal
    points at. The homeDecks breakdown is read BEFORE the op (afterwards
    odid is 0), and 'returned' is cross-checked against the post-op count.

    The already-empty case is gated BEFORE any undo entry exists: the
    backend happily writes an entry for an empty op (probe-verified), and
    popping an empty custom entry afterwards would push a phantom Redo
    item (the SPEC 16.2 hazard renameTag's ghost gate answers the same way).
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_EMPTY_FILTERED
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    if (deck_name is None) == (deck_id is None):
        raise PlusError('invalid_param',
                        'invalid parameter: exactly one of deckName/deckId is required')
    if deck_name is not None:
        if not isinstance(deck_name, str) or not deck_name:
            raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
        did = col.decks.id_for_name(deck_name)
        if did is None:
            raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
    else:
        if isinstance(deck_id, bool) or not isinstance(deck_id, int):
            raise PlusError('invalid_param', 'invalid parameter: deckId: integer required')
        did = deck_id
    deck = col.decks.get(did, default=False)
    if deck is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_id))
    if not deck.get('dyn'):
        # pre-checked so the refusal is coded and no undo entry ever exists;
        # the backend's own FilteredDeckError stays as a drift backstop
        raise PlusError('validation_error',
                        'deck is not a filtered deck: {}'.format(deck['name']))

    home_decks = _filtered_home_breakdown(col, col.db.all(
        'select odid, count() from cards where did = ? group by odid', did))
    pending = sum(home_decks.values())

    if dry_run:
        return {'wouldReturn': pending, 'homeDecks': home_decks, 'undoEntry': None}
    if pending == 0:
        return {'returned': 0, 'homeDecks': {}, 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        col.sched.empty_filtered_deck(did)
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'emptyFilteredDeck failed (batch reverted): {}'.format(e))

    # observation, not echo: the op returns plain OpChanges (no count), so
    # 'returned' is the pre-op residency minus whatever is still there
    remaining = col.db.scalar('select count() from cards where did = ?', did) or 0
    return {'returned': pending - remaining, 'homeDecks': home_decks,
            'undoEntry': undo_name}


#
# Filtered-deck build vocabulary (SPEC 32). Wire order names -> the backend's
# proto enum. The proto enum is OPEN — anki accepts order=99 silently and
# builds (probe-verified) — so the closed vocabulary lives here; the enum
# value equals the label's position in col.sched.filtered_deck_order_labels()
# (pinned by probe on 25.09.4).
#
FILTERED_DECK_ORDERS = {
    'oldestReviewedFirst': 0,
    'random': 1,
    'intervalsAscending': 2,
    'intervalsDescending': 3,
    'lapses': 4,
    'added': 5,
    'due': 6,
    'reverseAdded': 7,
    'retrievabilityAscending': 8,
    'retrievabilityDescending': 9,
    # Anki 26.9 added an 11th order (label 'Relative overdueness').
    'relativeOverdueness': 10,
}
_FILTERED_DECK_ORDER_NAMES = {v: k for k, v in FILTERED_DECK_ORDERS.items()}
# SearchTerm.limit is an unsigned 32-bit proto field: 2**32 raises a raw
# ValueError ("Value out of range", probe-verified), so the cap is enforced
# up front as a coded parameter error instead.
FILTERED_DECK_LIMIT_MAX = 2 ** 32 - 1
# (limit, order) defaults, read off the template deck anki's own dialog
# starts from (probe-verified): first filter 100/random, second 20/due.
FILTERED_DECK_TERM1_DEFAULTS = (100, 'random')
FILTERED_DECK_TERM2_DEFAULTS = (20, 'due')


def _validate_filter_term(col, search_query, limit, order, prefix, default_order):
    """Validate ONE filtered-deck search term (SPEC 32) -> (normalized
    search, limit, order enum int, order wire name).

    The search is validated AND normalized through anki's own parser
    (col.build_search_string — the same path notesSlim's query check rides),
    so what gets saved and echoed is the parser's canonical spelling (the
    multi-arg composition into the eligibility search parenthesizes OR
    terms itself, probe-verified). An empty search is refused
    explicitly: anki reads it as the WHOLE collection
    (build_search_string('') -> 'deck:*', probe-verified), which is too much
    deck to gather by accident — a caller who means that says deck:* out
    loud.
    """
    if not isinstance(search_query, str) or not search_query.strip():
        raise PlusError('invalid_param',
                        'invalid parameter: {}searchQuery: non-empty string '
                        'required (an empty search would gather from the '
                        'ENTIRE collection; pass deck:* explicitly if you '
                        'mean that)'.format(prefix))
    try:
        normalized = col.build_search_string(search_query)
    except SearchError as e:
        raise PlusError('invalid_param',
                        'invalid parameter: {}searchQuery: {}'.format(prefix, e))
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit < 1 or limit > FILTERED_DECK_LIMIT_MAX:
        raise PlusError('invalid_param',
                        'invalid parameter: {}limit: int between 1 and {} '
                        'required (anki stores an unsigned 32-bit int, and 0 '
                        'would gather nothing)'.format(
                            prefix, FILTERED_DECK_LIMIT_MAX))
    if order is None:
        order = default_order
    if not isinstance(order, str) or order not in FILTERED_DECK_ORDERS:
        raise PlusError('invalid_param',
                        'invalid parameter: {}order: one of {} required'.format(
                            prefix, sorted(FILTERED_DECK_ORDERS)))
    try:
        offered = len(col.sched.filtered_deck_order_labels())
    except Exception:
        offered = len(FILTERED_DECK_ORDERS)
    if FILTERED_DECK_ORDERS[order] >= offered:
        # e.g. relativeOverdueness on Anki < 26.9: the open proto would
        # store an order this Anki cannot sort by.
        raise PlusError('invalid_param',
                        'invalid parameter: {}order: {} needs a newer Anki '
                        '(this one offers {} orders)'.format(
                            prefix, order, offered))
    return normalized, limit, FILTERED_DECK_ORDERS[order], order


def _filtered_gather_pool(col, normalized_search, own_deck_id=None):
    """The card ids ONE filter term could gather right now (SPEC 32).

    Anki's gather exclusions, probe-verified on 25.09.4: suspended cards,
    buried cards, and cards sitting in OTHER filtered decks are never
    gathered. With own_deck_id (the rebuild reading), the deck's own
    cards ARE re-gatherable, so the residency exclusion widens to
    (-deck:filtered OR did:<this deck's id>). The own-deck disjunct is
    the deck ID, never the deck NAME (revision-19 fix pass): for a
    filtered deck literally named lowercase 'filtered', the writer emits
    deck:filtered unquoted and anki's parser reads that as the
    in-any-filtered-deck KEYWORD (case-sensitive — 'Filtered' matches
    the deck; quoting does not escape it; probe-verified on 25.09.4), so
    a name-based disjunction was a tautology that counted OTHER filters'
    cards as re-gatherable. did:<id> matches exactly the deck's current
    residents (filtered decks have no children and are never a home).
    """
    residency = '-deck:filtered'
    if own_deck_id is not None:
        residency = col.group_searches(
            anki.collection.SearchNode(
                negated=anki.collection.SearchNode(deck='filtered')),
            anki.collection.SearchNode(
                parsable_text='did:{}'.format(int(own_deck_id))),
            joiner='OR')
    return set(col.find_cards(col.build_search_string(
        normalized_search, '-is:suspended', '-is:buried', residency)))


def _predict_filtered_gather(pools_limits):
    """Total-gather bounds (lo, hi) for up to two (pool, limit) terms.

    One term is EXACT: min(limit, |pool|), the probe-verified formula. Two
    terms: anki gathers term 1 first, and term 2 skips only cards ALREADY
    GATHERED (probe-verified), so term 2's effective pool is pool2 minus x,
    the overlap cards term 1 actually consumed. x is only bounded —
    max(0, gather1 - |pool1 - pool2|) <= x <= min(gather1, |pool1 & pool2|)
    — and the bounds collapse to one number whenever term 1's limit does
    not bind, the pools are disjoint, or term 2's own limit caps both ends
    equally. Every other case genuinely depends on term 1's gather ORDER
    (RANDOM is nondeterministic), so no point prediction exists; callers
    report the bounds plus an 'exact' flag instead of a fake count. A zero
    total is always exact: any nonzero term-1 gather lifts both bounds.
    """
    if not pools_limits:
        return 0, 0
    pool1, limit1 = pools_limits[0]
    gather1 = min(limit1, len(pool1))
    if len(pools_limits) == 1:
        return gather1, gather1
    pool2, limit2 = pools_limits[1]
    overlap = len(pool1 & pool2)
    x_min = max(0, gather1 - (len(pool1) - overlap))
    x_max = min(gather1, overlap)
    gather2_hi = min(limit2, len(pool2) - x_min)
    gather2_lo = min(limit2, len(pool2) - x_max)
    return gather1 + gather2_lo, gather1 + gather2_hi


def create_filtered_deck(col, name, search_query, limit=100, order=None,
                         second_filter=None, reschedule=True, dry_run=False,
                         undo_label=None):
    """Create AND build a filtered (cram) deck from a search (SPEC 32.1).

    The API equivalent of Tools > Create Filtered Deck: one backend op
    (col.sched.add_or_update_filtered_deck) creates the deck, gathers the
    cards, and lands as ONE undoable entry — a single undo deletes the
    deck and returns every card (probe-verified). Defaults mirror anki's
    own new-filtered-deck template (100/random, second filter 20/due,
    reschedule on). The term list is capped at two BY CONSTRUCTION: anki
    saves a third term but never gathers it (probe-verified), and a param
    that saves dead config would be a lie.

    Stricter than the backend where the backend is silently surprising,
    every refusal fired BEFORE any undo entry exists:
      * taken name -> [duplicate] (anki silently renames to 'name+');
      * zero gatherable cards -> [validation_error], nothing created
        (allow_empty stays False, mirroring the GUI's own refusal);
      * filtered parent -> [validation_error] (anki forbids children under
        filtered decks);
      * un-normalized name -> [invalid_param] (the renameDeck rule: the
        backend silently rewrites padded/empty '::' components, which
        would make the reported name a lie).
    Missing '::' parents are legal and are created as REGULAR decks inside
    the same undoable op (probe-verified; the undo removes them too).
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_CREATE_FILTERED
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    if not isinstance(reschedule, bool):
        raise PlusError('invalid_param', 'invalid parameter: reschedule: boolean required')
    if not isinstance(name, str) or not name:
        raise PlusError('invalid_param', 'invalid parameter: name: string required')
    if any(not comp or comp != comp.strip() for comp in name.split('::')):
        raise PlusError(
            'invalid_param',
            'invalid parameter: name: every "::" component must be non-empty '
            'with no leading/trailing whitespace: {!r}'.format(name))

    _default_limit1, default_order1 = FILTERED_DECK_TERM1_DEFAULTS
    terms = [_validate_filter_term(col, search_query, limit, order, '',
                                   default_order1)]
    if second_filter is not None:
        if not isinstance(second_filter, dict):
            raise PlusError('invalid_param',
                            'invalid parameter: secondFilter: object with '
                            'searchQuery[, limit, order] required')
        unknown = sorted(set(second_filter) - {'searchQuery', 'limit', 'order'})
        if unknown:
            raise PlusError('invalid_param',
                            'invalid parameter: secondFilter: unknown key(s) '
                            '{}; allowed: searchQuery, limit, order'.format(unknown))
        default_limit2, default_order2 = FILTERED_DECK_TERM2_DEFAULTS
        terms.append(_validate_filter_term(
            col, second_filter.get('searchQuery'),
            second_filter.get('limit', default_limit2),
            second_filter.get('order'), 'secondFilter.', default_order2))

    # collision precheck: the backend NEVER errors here — it silently
    # uniquifies the name to 'name+' (probe-verified), after which the
    # response would report a name the deck does not carry. id_for_name
    # matches the way anki matches deck names (case-insensitively,
    # surrounding whitespace ignored) — exactly the collisions the backend
    # would dodge with '+'.
    if col.decks.id_for_name(name) is not None:
        raise PlusError('duplicate', 'deck already exists: {}'.format(name))
    # filtered-parent precheck, fired here so the refusal is coded and no
    # undo entry ever exists (popping an empty custom entry would push a
    # phantom Redo item — the SPEC 16.2 hazard); the backend's own
    # FilteredDeckError ("Filtered decks can not have child decks.") stays
    # as the drift backstop inside the try below.
    parts = name.split('::')
    for depth in range(1, len(parts)):
        ancestor_id = col.decks.id_for_name('::'.join(parts[:depth]))
        if ancestor_id is not None and col.decks.is_filtered(ancestor_id):
            raise PlusError('validation_error',
                            'cannot create {!r} under {!r}: filtered decks '
                            'can not have child decks'.format(
                                name, col.decks.name(ancestor_id)))

    pools = [_filtered_gather_pool(col, term[0]) for term in terms]
    lo, hi = _predict_filtered_gather(
        [(pool, term[1]) for pool, term in zip(pools, terms)])
    term_echo = [{'search': term[0], 'limit': term[1], 'order': term[3],
                  'eligible': len(pool)}
                 for term, pool in zip(terms, pools)]

    if dry_run:
        # a zero prediction is REPORTED here, never raised: answering "how
        # big would it be" with 0 is the dry run's whole point, and
        # wouldCreate: false says the real call would refuse. lo == 0
        # implies hi == 0 (_predict_filtered_gather), so the verdict never
        # straddles the refusal line.
        return {'wouldCreate': lo > 0, 'wouldGather': hi, 'exact': lo == hi,
                'wouldGatherMin': lo, 'wouldGatherMax': hi, 'name': name,
                'terms': term_echo, 'undoEntry': None}

    if hi == 0:
        # the GUI's own refusal, prechecked so nothing is created and no
        # undo entry ever exists (exact by the zero-total argument above)
        raise PlusError('validation_error',
                        'no cards would be gathered: suspended cards, buried '
                        "cards, and cards already in another filtered deck "
                        "are never gathered (anki's own rule) — nothing was "
                        'created; size the search first with dryRun=true')

    deck = col.sched.get_or_create_filtered_deck(deck_id=0)
    deck.name = name
    config = deck.config
    config.reschedule = reschedule
    # the template arrives with anki's own two prefilled default terms (and,
    # on old schedulers, v1 delays); clear both the way the GUI dialog does
    # (aqt/filtered_deck.py _update_deck) before appending ours
    del config.delays[:]
    del config.search_terms[:]
    for normalized, term_limit, order_enum, _order_name in terms:
        config.search_terms.append(FilteredDeckConfig.SearchTerm(
            search=normalized, limit=term_limit, order=order_enum))
    # deck.allow_empty stays False: the zero-gather refusal above IS the
    # contract, and the backend enforcing the same rule is the backstop

    target = col.add_custom_undo_entry(undo_name)
    try:
        changes = col.sched.add_or_update_filtered_deck(deck)
        col.merge_undo_entries(target)
    except FilteredDeckError as e:
        # drift backstop: both refusal classes the backend enforces here
        # were prechecked above, and the backend op is ATOMIC — nothing was
        # created (probe-verified) — so the honest code is the prechecks'
        # own [validation_error], not batch_reverted
        _revert_batch(col, undo_name)
        raise PlusError('validation_error', str(e))
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'createFilteredDeck failed (batch reverted): {}'.format(e))

    deck_id = int(changes.id)
    gathered = col.db.scalar('select count() from cards where did = ?',
                             deck_id) or 0
    # observations, not echoes: the stored name (the collision precheck
    # makes it equal to the request; reading it back keeps that a FACT) and
    # the post-op residency count
    return {'deckId': deck_id, 'name': col.decks.name(deck_id),
            'cardsGathered': gathered, 'terms': term_echo,
            'undoEntry': undo_name}


def rebuild_filtered_deck(col, deck_name=None, deck_id=None, dry_run=False,
                          undo_label=None):
    """Empty-then-regather ONE filtered deck by its saved terms (SPEC 32.2).

    The API equivalent of the filtered deck's own Rebuild button
    (col.sched.rebuild_filtered_deck): anki sends every current card home,
    then re-runs the deck's SAVED search terms from scratch, as one
    undoable op. Both halves are reported honestly — returnedFirst is the
    pre-op residency (observed BEFORE the op: the op does not report it),
    cardsGathered the post-op residency (the backend's own count agrees;
    the DB read is what gets reported). Selector prechecks mirror
    empty_filtered_deck verbatim. Rebuild-to-zero is anki's own behavior
    and succeeds silently; the one gated case is the full data no-op
    (empty deck whose saved terms would gather nothing) — the backend
    would happily write a do-nothing undo step there (probe-verified), so
    it is answered the way emptyFilteredDeck's already-empty gate is,
    before any undo entry exists.
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_REBUILD_FILTERED
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    if (deck_name is None) == (deck_id is None):
        raise PlusError('invalid_param',
                        'invalid parameter: exactly one of deckName/deckId is required')
    if deck_name is not None:
        if not isinstance(deck_name, str) or not deck_name:
            raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
        did = col.decks.id_for_name(deck_name)
        if did is None:
            raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
    else:
        if isinstance(deck_id, bool) or not isinstance(deck_id, int):
            raise PlusError('invalid_param', 'invalid parameter: deckId: integer required')
        did = deck_id
    deck = col.decks.get(did, default=False)
    if deck is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_id))
    if not deck.get('dyn'):
        # pre-checked so the refusal is coded and no undo entry ever exists;
        # the backend's own FilteredDeckError stays as a drift backstop
        raise PlusError('validation_error',
                        'deck is not a filtered deck: {}'.format(deck['name']))

    returned_first = col.db.scalar(
        'select count() from cards where did = ?', did) or 0

    # the saved config, via the same read the GUI's edit dialog opens with
    # (a read, not a write: the dry path below is test-locked to leave the
    # undo status byte-identical). Anki GATHERS only the first two saved
    # terms — a third is stored but dead (probe-verified) — so the
    # prediction uses exactly the two the rebuild will.
    saved = col.sched.get_or_create_filtered_deck(deck_id=did)
    saved_terms = list(saved.config.search_terms)
    used_terms = saved_terms[:2]
    pools_limits = []
    term_echo = []
    for index, term in enumerate(used_terms):
        try:
            normalized = col.build_search_string(term.search)
        except SearchError as e:
            # not the caller's parameter — the DECK's saved search is broken
            # (an external writer): coded refusal on both paths, before any
            # undo entry exists, instead of a mid-op backend failure
            raise PlusError('validation_error',
                            "the deck's saved search term {} does not parse: "
                            '{}'.format(index + 1, e))
        pool = _filtered_gather_pool(col, normalized, own_deck_id=did)
        pools_limits.append((pool, int(term.limit)))
        term_echo.append({'search': normalized, 'limit': int(term.limit),
                          'order': _FILTERED_DECK_ORDER_NAMES.get(
                              int(term.order), int(term.order)),
                          'eligible': len(pool)})
    lo, hi = _predict_filtered_gather(pools_limits)

    if dry_run:
        return {'wouldReturn': returned_first, 'wouldGather': hi,
                'exact': lo == hi, 'wouldGatherMin': lo, 'wouldGatherMax': hi,
                'terms': term_echo,
                'termsIgnored': max(0, len(saved_terms) - 2),
                'undoEntry': None}

    if returned_first == 0 and hi == 0:
        # full data no-op, gated BEFORE any undo entry exists (the SPEC
        # 16.2 phantom-redo hazard; emptyFilteredDeck's already-empty gate,
        # answered the same way). A zero prediction is always EXACT: any
        # nonzero term-1 gather lifts both bounds above zero.
        return {'cardsGathered': 0, 'returnedFirst': 0, 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        col.sched.rebuild_filtered_deck(did)
        col.merge_undo_entries(target)
    except FilteredDeckError as e:
        # drift backstop (the dyn precheck above makes this unreachable);
        # the backend op is atomic — nothing changed
        _revert_batch(col, undo_name)
        raise PlusError('validation_error', str(e))
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'rebuildFilteredDeck failed (batch reverted): {}'.format(e))

    gathered = col.db.scalar('select count() from cards where did = ?', did) or 0
    return {'cardsGathered': gathered, 'returnedFirst': returned_first,
            'undoEntry': undo_name}


def _empty_cards_index(col, report):
    """{cardId: (ord, home deck id)} for every card in an EmptyCardsReport.

    Home is odid-aware (a card visiting a filtered deck belongs to its home
    deck — the same rule as the SPEC 20 scope select). Handlers are
    serialized (SPEC 3.1), so the select sees exactly the report's state."""
    all_cids = [cid for note in report.notes for cid in note.card_ids]
    index = {}
    for start in range(0, len(all_cids), SQL_IN_CHUNK):
        chunk = all_cids[start:start + SQL_IN_CHUNK]
        for cid, ord_, home in col.db.all(
                'select id, ord, (case when odid != 0 then odid else did end) '
                'from cards where id in ({})'.format(
                    ','.join(str(int(c)) for c in chunk))):
            index[cid] = (ord_, home)
    return index


def get_empty_cards(col, deck_name=None):
    """Anki's Tools > Empty Cards report as data (SPEC 30.1). Read-only.

    col.get_empty_cards() is a pure backend read (probe: undo status
    byte-identical, stable across calls). The report's card_ids come in the
    backend's own order — the dialog keeps card_ids[0] of an all-empty
    note, so that order IS the protection contract and is preserved here.
    """
    if deck_name is not None and (not isinstance(deck_name, str) or not deck_name):
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    scope = None
    if deck_name is not None:
        did = col.decks.id_for_name(deck_name)
        if did is None:
            raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
        scope = {int(x) for x in col.decks.deck_and_child_ids(did)}

    report = col.get_empty_cards()
    index = _empty_cards_index(col, report)
    notes = []
    for note in report.notes:
        cids = list(note.card_ids)
        if scope is not None and not any(index[cid][1] in scope for cid in cids):
            # deck scoping is at-least-one-empty-card-homed-here; a listed
            # note still reports ALL its empty cards (deletion is per note,
            # and empty siblings can live in other decks)
            continue
        if note.will_delete_note:
            protected = cids[0]
            will_delete = cids[1:]
        else:
            protected = None
            will_delete = cids
        notes.append({'noteId': note.note_id,
                      'ords': [index[cid][0] for cid in cids],
                      'willDeleteCards': will_delete,
                      'protectedCard': protected})
    return {'notes': notes, 'total': len(notes)}


def delete_empty_cards(col, note_ids=None, dry_run=False, undo_label=None):
    """Delete empty cards like anki's own dialog would (SPEC 30.2).

    Mirrors aqt's EmptyCardsDialog._delete_cards with keep_notes=True (the
    dialog's shipped default): an all-empty note keeps card_ids[0] and the
    note itself is never deleted — remove_cards_and_orphaned_notes only
    removes a note when its LAST card goes, which the protection makes
    impossible, and notesPreserved post-checks exactly that claim.
    """
    undo_name = sanitize_undo_label(undo_label) or UNDO_DELETE_EMPTY
    if not isinstance(dry_run, bool):
        raise PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
    if note_ids is not None and (not isinstance(note_ids, list) or not all(
            isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids)):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')

    report = col.get_empty_cards()
    by_note = {note.note_id: note for note in report.notes}

    skipped = []
    if note_ids is None:
        targets = list(report.notes)
    else:
        # dedupe, first occurrence wins (the SPEC 16 precheck contract);
        # skipped is keyed noteId (the SPEC 21 precedent) — requested ids
        # the report does not cover are reported, never silently dropped
        targets = []
        for nid in dict.fromkeys(note_ids):
            note = by_note.get(nid)
            if note is not None:
                targets.append(note)
                continue
            try:
                col.get_note(nid)
                skipped.append({'noteId': nid, 'reason': 'no empty cards'})
            except NotFoundError:
                skipped.append({'noteId': nid, 'reason': 'note was not found'})

    to_delete = []
    protected = []
    notes_affected = 0
    for note in targets:
        cids = list(note.card_ids)
        if note.will_delete_note:
            # the dialog's keep_notes rule: leave the first card
            protected.append({'noteId': note.note_id, 'cardId': cids[0]})
            deletable = cids[1:]
        else:
            deletable = cids
        if deletable:
            to_delete.extend(deletable)
            notes_affected += 1

    if dry_run:
        return {'wouldDelete': to_delete, 'notesAffected': notes_affected,
                'protected': protected, 'skipped': skipped, 'undoEntry': None}
    if not to_delete:
        # data no-op: nothing deletable (no empty cards at all, or only
        # protected last cards) — nothing written, undo stack untouched
        return {'cardsDeleted': 0, 'deletedCardIds': [], 'notesAffected': 0,
                'protected': protected, 'notesPreserved': True,
                'skipped': skipped, 'undoEntry': None}

    target = col.add_custom_undo_entry(undo_name)
    try:
        # the dialog's own removal op; OpChangesWithCount = cards removed
        count = col.remove_cards_and_orphaned_notes(to_delete).count
        col.merge_undo_entries(target)
    except Exception as e:
        _revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'deleteEmptyCards failed (batch reverted): {}'.format(e))

    if count == len(to_delete):
        deleted = to_delete
    else:
        # backend disagreed with the report (never observed): re-read which
        # of the asked cards are really gone and report those (SPEC 27.4)
        survivors = set()
        for start in range(0, len(to_delete), SQL_IN_CHUNK):
            chunk = to_delete[start:start + SQL_IN_CHUNK]
            survivors.update(col.db.list(
                'select id from cards where id in ({})'.format(
                    ','.join(str(int(c)) for c in chunk))))
        deleted = [cid for cid in to_delete if cid not in survivors]
        deleted_set = set(deleted)
        notes_affected = 0
        for note in targets:
            cids = list(note.card_ids)
            deletable = cids[1:] if note.will_delete_note else cids
            if any(cid in deleted_set for cid in deletable):
                notes_affected += 1

    if not deleted:
        # the op wrote nothing after all: pop the empty custom entry so the
        # Undo menu matches undoEntry null (Deviation #7)
        _revert_batch(col, undo_name)
        return {'cardsDeleted': 0, 'deletedCardIds': [], 'notesAffected': 0,
                'protected': protected, 'notesPreserved': True,
                'skipped': skipped, 'undoEntry': None}

    # the core promise, POST-CHECKED (the renameDeck configPreserved
    # precedent): every note we kept a last card for must still exist
    notes_preserved = True
    protected_nids = [entry['noteId'] for entry in protected]
    if protected_nids:
        found = set()
        for start in range(0, len(protected_nids), SQL_IN_CHUNK):
            chunk = protected_nids[start:start + SQL_IN_CHUNK]
            found.update(col.db.list(
                'select id from notes where id in ({})'.format(
                    ','.join(str(int(n)) for n in chunk))))
        notes_preserved = all(nid in found for nid in protected_nids)

    return {'cardsDeleted': len(deleted), 'deletedCardIds': deleted,
            'notesAffected': notes_affected, 'protected': protected,
            'notesPreserved': notes_preserved, 'skipped': skipped,
            'undoEntry': undo_name}


#
# Sync helpers (SPEC 18) — pure logic; the job state machine lives in plus.py
#

def bounded_sync_auth(auth, timeout_secs):
    """Copy of a SyncAuth with io_timeout_secs clamped for status probes.

    pm.sync_auth() carries pm.network_timeout() (default 60 s) — far too long
    for a poll running on the Qt main thread. The proto endpoint field reads
    as '' when unset; that maps back to unset (None) here.
    """
    if isinstance(timeout_secs, bool) or not isinstance(timeout_secs, int) or timeout_secs < 1:
        raise PlusError('invalid_param', 'invalid parameter: timeoutSecs: int >= 1 required')
    return anki.sync.SyncAuth(hkey=auth.hkey,
                              endpoint=auth.endpoint or None,
                              io_timeout_secs=timeout_secs)


def local_sync_dirty(col):
    """Read-only local dirtiness check (SPEC 18): no network, no writes.

    ls = last-sync ms epoch, mod = collection mod-time ms (col table).
    dirty when mod > ls (normal changes) or scm > ls (schema changed —
    col.schema_changed(), which itself is a read-only select).
    """
    ls, mod = col.db.first('select ls, mod from col')
    # bool(): schema_changed() surfaces SQLite's raw 0/1 int, not a bool
    return {'lastSyncMs': ls, 'modMs': mod,
            'dirty': bool(mod > ls or col.schema_changed())}


def classify_sync_error(exc):
    """Map a sync exception to a stable code string (SPEC 18).

    Mirrors aqt.sync.handle_sync_error's dispatch (SP/aqt/sync.py:69-76)
    without any of its dialogs: SyncError kind AUTH -> 'auth_failed'
    (plus.py then clears stored auth, as aqt does), NetworkError ->
    'offline', Interrupted -> 'aborted', anything else -> 'error'.
    """
    if isinstance(exc, SyncError):
        return 'auth_failed' if exc.kind is SyncErrorKind.AUTH else 'error'
    if isinstance(exc, NetworkError):
        return 'offline'
    if isinstance(exc, Interrupted):
        return 'aborted'
    return 'error'


#
# AnkiHub suggestion helpers (SPEC 19) — pure logic only. This module never
# imports the AnkiHub add-on (nor aqt); the bridge that does lives in plus.py.
# All dialog-replication facts below were verified against the installed
# add-on version 2026-08-10.1.
#

ANKIHUB_ADDON_PACKAGE = '1322529746'
ANKIHUB_TESTED_ADDON_VERSION = '2026-08-10.1'

# settings.RATIONALE_FOR_CHANGE_MAX_LENGTH in the tested add-on. The limit
# lives only in their dialog widget (rationale_edit trim loop), so the API
# must enforce it here. The widget deletes chars while
# len >= RATIONALE_FOR_CHANGE_MAX_LENGTH (suggestion_dialog.py:676-677), so
# the dialog's effective cap is 1023 — the API byte-matches that (server
# acceptance of a 1024th character is unverified; no network calls allowed).
ANKIHUB_RATIONALE_MAX_LENGTH = 1024

# SuggestionType wire values (ankihub_client/models.py:21-30). The enum
# values are (wire, label) tuples; the wire value is value[0].
ANKIHUB_CHANGE_TYPES = ('updated_content', 'new_content', 'spelling/grammar',
                        'content_error', 'new_card_to_add', 'new_tags',
                        'updated_tags', 'delete', 'other')

# change type -> SourceType options the dialog offers for it
# (suggestion_dialog.py change_type_to_source_types). The Source widget is
# shown ONLY for these change types — new/updated content additionally gated
# on the target being the AnKing deck; delete's source is shown on any deck.
ANKIHUB_SOURCE_TYPES_BY_CHANGE_TYPE = {
    'new_content': ('AMBOSS', 'UWorld', 'Society Guidelines', 'Other'),
    'updated_content': ('AMBOSS', 'UWorld', 'Society Guidelines', 'Other'),
    'delete': ('Duplicate Note',),
}

# SourceTypes whose input text may be left empty (the dialog drops the
# "(Required)" label for these; source_types_where_input_is_optional)
ANKIHUB_OPTIONAL_SOURCE_TYPES = ('Duplicate Note',)

# change types for which the AnKing deck REQUIRES a source object
ANKIHUB_SOURCE_REQUIRED_CHANGE_TYPES = ('new_content', 'updated_content')

# the dialog's UWorld step dropdown options are 'Step 1'..'Step 3'
ANKIHUB_UWORLD_STEPS = (1, 2, 3)

# ChangeSuggestionResult member name -> locked API result string
ANKIHUB_CHANGE_RESULTS = {'SUCCESS': 'success', 'NO_CHANGES': 'noChanges',
                          'ANKIHUB_NOT_FOUND': 'notFoundOnAnkiHub',
                          'EMPTY_FIRST_FIELD': 'emptyFirstField'}

# Optional-tag staging (SPEC 33). TAG_FOR_OPTIONAL_TAGS in the add-on's
# main/note_conversion.py:15 is 'AnkiHub_Optional'; its dialog only picks up
# tags with at least three '::' segments ('AnkiHub_Optional::<TagGroup>::
# <Tag>' — main/optional_tag_suggestions.py filters on
# len(tag.split('::', maxsplit=2)) == 3), so both rules are enforced HERE,
# before anything is written. The prefix is required in its canonical
# spelling: the add-on's own regex is case-insensitive, but the tag-group
# segment is matched verbatim and Anki preserves tag case — one canonical
# spelling in the collection beats a case-variant mess.
ANKIHUB_OPTIONAL_TAG_PREFIX = 'AnkiHub_Optional::'
# Per-call ceiling on the staged note set: a runaway loop must fail, not
# stage. Counted on the DEDUPLICATED note ids (the real workload).
ANKIHUB_OPTIONAL_TAG_NOTE_CEILING = 500
# Default undoLabel body for the staging tag write; sanitize_undo_label
# turns it into UNDO_STAGE_OPTIONAL_TAG (lockstep test-locked).
ANKIHUB_STAGE_TAG_LABEL = 'Stage Optional Tag'
# The human's remaining move after a real staging, served verbatim in the
# response's nextStep key: the action stops at the Browser selection, and
# both AnkiHub-touching clicks (this menu item, then Submit in their dialog)
# are the human's own.
ANKIHUB_STAGE_NEXT_STEP = ('right-click the selection -> AnkiHub -> '
                           'Suggest Optional Tags')

# call-time feature detection: these functions must exist on the add-on's
# main.suggestions module with AT LEAST these keyword parameters
ANKIHUB_REQUIRED_SIGNATURES = {
    'suggest_note_update': ('note', 'change_type', 'comment',
                            'media_upload_cb', 'auto_accept'),
    'suggest_new_note': ('note', 'comment', 'ankihub_did',
                         'media_upload_cb', 'auto_accept'),
    'resubmit_new_note_as_change_suggestion': ('note', 'ah_did',
                                               'conflicting_ah_nid',
                                               'change_type', 'comment',
                                               'auto_accept'),
    'has_empty_first_field': ('note',),
    'parse_duplicate_anki_id_error': ('errors',),
}

# fragment of the server's 400 non_field_error for a change suggestion whose
# fields/tags match the server revision (main/suggestions.py:64)
ANKIHUB_NO_CHANGES_ERROR_FRAGMENT = "don't have any changes to the original note"
ANKIHUB_SYNC_FIRST_ADVICE = (' (the note may already match the AnkiHub revision'
                             ' - sync with AnkiHub first, then re-suggest)')


def validate_ankihub_change_type(change_type):
    if not isinstance(change_type, str) or change_type not in ANKIHUB_CHANGE_TYPES:
        raise PlusError('invalid_param', 'invalid parameter: changeType: one of {} required'.format(
            ', '.join(ANKIHUB_CHANGE_TYPES)))
    return change_type


def validate_ankihub_rationale(rationale):
    if not isinstance(rationale, str) or not rationale.strip():
        raise PlusError('rationale_invalid', 'RATIONALE_INVALID: rationale must be a non-empty string')
    if len(rationale) >= ANKIHUB_RATIONALE_MAX_LENGTH:
        # >= matches the dialog widget's trim loop: max 1023 characters
        raise PlusError('rationale_invalid',
                        'RATIONALE_INVALID: rationale is {} characters; the '
                        'AnkiHub dialog caps it at {}'.format(
                            len(rationale), ANKIHUB_RATIONALE_MAX_LENGTH - 1))
    return rationale


def validate_ankihub_optional_tag(tag):
    """The staged optional tag (SPEC 33), validated before ANY write or UI.

    Shape errors (wrong type, empty, embedded whitespace — bulk_add_tags
    splits tag strings on whitespace, so a spaced 'tag' would silently
    become several tags, only the first of them optional) are
    [invalid_param]; a well-formed Anki tag that is not a suggestible
    optional tag (wrong prefix, fewer than three '::' segments, an empty
    segment) is refused on semantic grounds -> [validation_error], because
    the AnkiHub dialog would silently ignore it.
    """
    if not isinstance(tag, str) or not tag.strip():
        raise PlusError('invalid_param', 'invalid parameter: tag: non-empty string required')
    if tag != ''.join(tag.split()):
        raise PlusError('invalid_param', 'invalid parameter: tag: whitespace is not allowed '
                        'in a tag (it would split into several tags)')
    if not tag.startswith(ANKIHUB_OPTIONAL_TAG_PREFIX):
        raise PlusError('validation_error',
                        "VALIDATION_ERROR: tag must start with '{}' (canonical spelling) - "
                        'this action only stages OPTIONAL tag suggestions'.format(
                            ANKIHUB_OPTIONAL_TAG_PREFIX))
    parts = tag.split('::')
    if len(parts) < 3 or any(not part for part in parts):
        raise PlusError('validation_error',
                        "VALIDATION_ERROR: tag needs the shape '{}<TagGroup>::<Tag>' "
                        '(at least three non-empty :: segments) - the AnkiHub dialog '
                        'ignores optional tags with fewer'.format(ANKIHUB_OPTIONAL_TAG_PREFIX))
    return tag


def validate_ankihub_optional_tag_note_ids(note_ids):
    """The staged note-id set (SPEC 33): a non-empty list of ints,
    deduplicated preserving first occurrence, capped at
    ANKIHUB_OPTIONAL_TAG_NOTE_CEILING unique notes (a runaway loop should
    fail, not stage). Returns the deduplicated list."""
    if not isinstance(note_ids, list) or not note_ids:
        raise PlusError('invalid_param', 'invalid parameter: noteIds: non-empty list required')
    if not all(isinstance(nid, int) and not isinstance(nid, bool) for nid in note_ids):
        raise PlusError('invalid_param', 'invalid parameter: noteIds: ints required')
    deduped = list(dict.fromkeys(note_ids))
    if len(deduped) > ANKIHUB_OPTIONAL_TAG_NOTE_CEILING:
        raise PlusError('invalid_param',
                        'invalid parameter: noteIds: at most {} notes per staging call '
                        '(got {} unique ids) - split the set'.format(
                            ANKIHUB_OPTIONAL_TAG_NOTE_CEILING, len(deduped)))
    return deduped


def _ankihub_source_parts(source, allowed_types):
    """Validate a {type, text[, step]} source; return (type, raw_text, line).

    line is the dialog's exact comment suffix (_comment_with_source,
    suggestion_dialog.py:507-512): '\\nSource: {type} - {text}', with the
    UWorld step dropdown text prepended to the text ('Step N ',
    suggestion_dialog.py:963-970). line is '' when raw_text is blank — the
    dialog only folds a source whose text carries content.
    """
    if not isinstance(source, dict):
        raise PlusError('invalid_param', 'invalid parameter: source: object {type, text} required')
    unknown = sorted(set(source) - {'type', 'text', 'step'})
    if unknown:
        raise PlusError('invalid_param', 'invalid parameter: source: unknown key(s): {}'.format(
            ', '.join(str(key) for key in unknown)))
    source_type = source.get('type')
    if not isinstance(source_type, str) or source_type not in allowed_types:
        raise PlusError('invalid_param', 'invalid parameter: source.type: one of {} required '
                        'here'.format(', '.join(allowed_types)))
    text = source.get('text', '')
    if not isinstance(text, str):
        raise PlusError('invalid_param', 'invalid parameter: source.text: string required')
    step = source.get('step')
    if source_type == 'UWorld':
        if isinstance(step, bool) or not isinstance(step, int) \
                or step not in ANKIHUB_UWORLD_STEPS:
            raise PlusError('invalid_param', 'invalid parameter: source.step: 1, 2 or 3 '
                            'required for UWorld sources')
        folded_text = 'Step {} {}'.format(step, text)
    else:
        if step is not None:
            raise PlusError('invalid_param', 'invalid parameter: source.step: only valid for '
                            'UWorld sources')
        folded_text = text
    if not text.strip():
        return source_type, text, ''
    return source_type, text, '\nSource: {} - {}'.format(source_type, folded_text)


def ankihub_comment_for_update(rationale, change_type, source, for_anking_deck):
    """Final comment for a change suggestion, replicating the AnkiHub dialog's
    Source rules exactly (suggestion_dialog.py:778-786, 829-846):

    - a Source exists only for new_content/updated_content on the AnKing deck
      (REQUIRED there, non-empty text) and for delete on any deck (optional,
      'Duplicate Note' only); anywhere else a source param is rejected
    - the folded line is '\\nSource: {type} - {text}' with UWorld's 'Step N '
      prefix; a blank optional source folds nothing
    """
    rationale = validate_ankihub_rationale(rationale)
    change_type = validate_ankihub_change_type(change_type)
    anking_source = (change_type in ANKIHUB_SOURCE_REQUIRED_CHANGE_TYPES
                     and for_anking_deck)
    source_shown = anking_source or change_type == 'delete'
    if source is None:
        if anking_source:
            raise PlusError('source_required',
                            "SOURCE_REQUIRED: the AnKing deck requires a "
                            "source {{type, text}} for changeType '{}' "
                            "(types: {})".format(
                                change_type,
                                ', '.join(ANKIHUB_SOURCE_TYPES_BY_CHANGE_TYPE[change_type])))
        return rationale
    if not source_shown:
        raise PlusError('invalid_param', "invalid parameter: source: not accepted for "
                        "changeType '{}'{} - the AnkiHub dialog offers a "
                        "Source only for new_content/updated_content on the "
                        "AnKing deck and for delete".format(
                            change_type,
                            '' if change_type in ANKIHUB_SOURCE_REQUIRED_CHANGE_TYPES
                            else ' on any deck'))
    source_type, raw_text, line = _ankihub_source_parts(
        source, ANKIHUB_SOURCE_TYPES_BY_CHANGE_TYPE[change_type])
    if source_type not in ANKIHUB_OPTIONAL_SOURCE_TYPES and not raw_text.strip():
        raise PlusError('source_required',
                        'SOURCE_REQUIRED: source.text must be non-empty for '
                        '{} sources'.format(source_type))
    return rationale + line


def ankihub_comment_for_new_note(rationale, source):
    """Final comment for a new-note suggestion. The add-on's new-note dialog
    flow has NO Source widget and submits the rationale alone
    (suggestion_dialog.py:373-376); the optional source here is a locked API
    extension folded with the identical line format. 'Duplicate Note' is
    excluded — it cannot describe a brand-new note.
    """
    rationale = validate_ankihub_rationale(rationale)
    if source is None:
        return rationale
    _source_type, _raw_text, line = _ankihub_source_parts(
        source, ANKIHUB_SOURCE_TYPES_BY_CHANGE_TYPE['new_content'])
    return rationale + line


def map_ankihub_http_error(status_code, body):
    """AnkiHubHTTPError -> (taxonomy code, message); pure and testable.

    400 = server validation (body passed through; the 'no changes vs server
    revision' error gets sync-with-AnkiHub-first advice appended), 401 =
    bad/expired token, 403 = permission/subscription, 404 = note deleted or
    tombstoned on AnkiHub, 429 = rate limited, anything else (5xx included)
    = NETWORK_ERROR. body may be parsed JSON, a text snippet, or None.
    """
    if isinstance(body, str):
        detail = body
    elif body is None:
        detail = ''
    else:
        detail = json.dumps(body, separators=(',', ':'))
    if status_code == 400:
        message = detail or 'validation failed'
        if ANKIHUB_NO_CHANGES_ERROR_FRAGMENT in message:
            message += ANKIHUB_SYNC_FIRST_ADVICE
        return 'VALIDATION_ERROR', message
    if status_code == 401:
        return ('ANKIHUB_NOT_LOGGED_IN', 'AnkiHub rejected the stored token '
                '(401) - log in through the AnkiHub add-on')
    if status_code == 403:
        message = body.get('detail') if isinstance(body, dict) else None
        return 'PERMISSION_DENIED', message or detail or 'permission denied (403)'
    if status_code == 404:
        return ('NOTE_DELETED_ON_ANKIHUB', 'the note does not exist on '
                'AnkiHub (deleted or tombstoned)')
    if status_code == 429:
        return ('RATE_LIMITED', 'AnkiHub rate limit hit (429) - wait before '
                'submitting more suggestions')
    return 'NETWORK_ERROR', 'unexpected AnkiHub response: HTTP {}{}'.format(
        status_code, ' ' + detail if detail else '')


def map_ankihub_change_result(result_name):
    """ChangeSuggestionResult member NAME -> locked API result string."""
    mapped = ANKIHUB_CHANGE_RESULTS.get(result_name)
    if mapped is None:
        raise PlusError('incompatible_ankihub_addon',
                        'INCOMPATIBLE_ANKIHUB_ADDON: unknown '
                        'ChangeSuggestionResult member {!r} (this bridge was '
                        'tested against add-on version {})'.format(
                            result_name, ANKIHUB_TESTED_ADDON_VERSION))
    return mapped


def ankihub_missing_params(param_names, function_name):
    """Names from ANKIHUB_REQUIRED_SIGNATURES[function_name] absent from
    param_names, sorted. Non-empty means the installed add-on's signature
    drifted from the tested version -> INCOMPATIBLE_ANKIHUB_ADDON."""
    return sorted(set(ANKIHUB_REQUIRED_SIGNATURES[function_name]) - set(param_names))


#
# SPEC 34 — First Aid pages from the user's own PDF (revision 21). The page
# finding and drawing live in firstaid.py (ported from UBridge); these are
# the request rules, so they raise the house PlusError like every action.
#

FIRST_AID_CONFIG_KEY = 'first_aid_pdf'  # UBridge's key name, kept on purpose (SPEC 34.1)
FIRST_AID_INDEX_FILE = 'first_aid_index.json'  # in the add-on's user_files, never the repo
FIRST_AID_MAX_TAGS = 100  # firstAidFind: tags per call
FIRST_AID_NO_WINDOW_MESSAGE = ("Anki's main window is not open yet, so there is nowhere to show "
                               "the file dialog - try again once Anki has started")
FIRST_AID_DIALOG_TITLE = 'Agent Connect: choose your First Aid PDF'


def validate_first_aid_tags(tags):
    """firstAidFind's tags: a list of at most FIRST_AID_MAX_TAGS strings.
    Strings that are not First Aid topic tags are not an error — they map
    to null in the reply."""
    if not isinstance(tags, list):
        raise PlusError('invalid_param', 'invalid parameter: tags: list required')
    if len(tags) > FIRST_AID_MAX_TAGS:
        raise PlusError('invalid_param',
                        'invalid parameter: tags: at most {} tags per call (got {}) - '
                        'split the list'.format(FIRST_AID_MAX_TAGS, len(tags)))
    if not all(isinstance(tag, str) for tag in tags):
        raise PlusError('invalid_param', 'invalid parameter: tags: strings required')
    return tags


def validate_first_aid_page(page):
    """firstAidPage's page: an int (its range is checked against the PDF)."""
    if isinstance(page, bool) or not isinstance(page, int):
        raise PlusError('invalid_param', 'invalid parameter: page: integer required')
    return page


def validate_first_aid_tag(tag):
    """firstAidPage's optional tag: a string or null."""
    if tag is not None and not isinstance(tag, str):
        raise PlusError('invalid_param', 'invalid parameter: tag: string or null required')
    return tag


def first_aid_page_range_error(page_count):
    """The [invalid_param] for a page the PDF does not have."""
    if page_count <= 0:
        return PlusError('invalid_param', 'invalid parameter: page: the First Aid PDF has no pages')
    return PlusError('invalid_param',
                     'invalid parameter: page: integer 0-{} required (the First Aid PDF has '
                     '{} pages)'.format(page_count - 1, page_count))
