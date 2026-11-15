# Headless suite for the SPEC 37 collection doctor (revision 24, doctor track):
#
#   1. purity      — mechanic.py loads standalone (core as a plain module) with
#                    no aqt / PyQt6 pulled in.
#   2. clean       — a fresh, sensibly populated collection gets ZERO findings
#                    (any severity); overview counts match the collection; every
#                    read-only action and every dry run is provably zero-write
#                    (table fingerprints, media + trash listings, undo state).
#   3. planted     — every doctor check finds its deliberately planted defect,
#                    with the planted id in sampleIds and a concrete next step.
#   4. scope       — deckName scoping, checks subset, parameter refusals.
#   5. duplicates  — findDuplicateNotes groups, tagging as ONE undo entry.
#   6. leeches + forecast.
#   7. checkDatabase — backup first, Anki's problem lines, schema/full-sync truth,
#                    the doctor's databaseIntegrity findings gone afterwards.
#   8. checkMedia  — dry scan predicts; the real check renames + rewrites +
#                    clears undo, and says so.
#   9. media trash — refusals (referenced, underscore, path), dry/real, not on
#                    the undo stack, restore incl. a name clash.
#  10. lockstep    — registries, plusInfo docs, background allowlist, docs, and
#                    every wrapper called once through PlusMixin.
#
# Run with: <anki-venv>/bin/python tests/headless_doctor_test.py
# FRESH scratch collections only; never touches ~/Library/Application Support/Anki2/.
# ZERO NETWORK (socket deny-guard).

import _suite_expected as EXPECTED
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import traceback
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(os.environ.get("ANCP_TEST_SCRATCH") or tempfile.mkdtemp(
    prefix="ancp_doctor_"), "doctor_suite")
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), "scratch under ~/Library"
assert "Anki2" not in SCRATCH
if os.path.exists(SCRATCH):
    shutil.rmtree(SCRATCH)
os.makedirs(SCRATCH)
sys.dont_write_bytecode = True

# ------------------------------------------------------------------ purity
def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("core", os.path.join(REPO, "connect_plus", "core.py"))
_load("mechanic", os.path.join(REPO, "connect_plus", "mechanic.py"))
assert "aqt" not in sys.modules, "mechanic.py (or core.py) pulled in aqt"
assert not any(m.startswith("PyQt6") for m in sys.modules), "pulled in PyQt6"

# ------------------------------------------------------------------ net guard
def _deny(*args, **kwargs):
    raise RuntimeError("network access blocked by headless_doctor_test")


socket.socket.connect = _deny
socket.socket.connect_ex = _deny
socket.create_connection = _deny
socket.getaddrinfo = _deny

# ------------------------------------------------------------------ package
PKG = "ancp_doctor_pkg"
pkg = types.ModuleType(PKG)
pkg.__path__ = [os.path.join(REPO, "connect_plus")]
pkg.__package__ = PKG
sys.modules[PKG] = pkg
plus = importlib.import_module(PKG + ".plus")
core = sys.modules[PKG + ".core"]
mech = sys.modules[PKG + ".mechanic"]

import anki.lang  # noqa: E402
anki.lang.set_lang("en_US")
from anki.collection import Collection  # noqa: E402

RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append((name, True))
        print("PASS  %s" % name)
    except Exception:
        RESULTS.append((name, False))
        print("FAIL  %s\n%s" % (name, traceback.format_exc()))


def raises(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except core.PlusError as e:
        assert e.code == code, str(e)
        return str(e)
    raise AssertionError("expected [%s]" % code)


def new_col(name):
    folder = os.path.join(SCRATCH, name)
    os.makedirs(folder)
    return Collection(os.path.join(folder, "collection.anki2"))


def put_media(col, name, data):
    with open(os.path.join(col.media.dir(), name), "wb") as handle:
        handle.write(data)


def add(col, notetype, deck, tags=None, **fields):
    note = col.new_note(col.models.by_name(notetype))
    for key, value in fields.items():
        note[key] = value
    note.tags = tags or []
    col.add_note(note, col.decks.id(deck))
    return note


def fingerprint(col):
    digest = hashlib.sha256()
    for table in ("col", "notes", "cards", "revlog", "decks", "deck_config", "notetypes",
                  "tags", "config", "graves"):
        digest.update(repr(col.db.all("select * from %s order by 1" % table)).encode())
    status = col.undo_status()
    media = sorted(os.listdir(col.media.dir()))
    trash_dir = os.path.join(os.path.dirname(col.media.dir()), "media.trash")
    trash = sorted(os.listdir(trash_dir)) if os.path.isdir(trash_dir) else []
    return digest.hexdigest(), status.undo, status.redo, status.last_step, media, trash


def kinds(report):
    return {(f["check"], f["kind"]): f for f in report["findings"]}


def populate_clean(col):
    # Anki stores its day-rollover settings ('localOffset', 'rollover') the
    # first time anything asks for today; the GUI does that on profile open,
    # so prime it here, as every real collection already has them
    col.sched.today
    put_media(col, "heart.png", b"\x89PNG" + b"h" * 500)
    put_media(col, "_static.css", b"body{}")
    for i in range(12):
        add(col, "Basic", "Cardio::Heart", tags=["cardio"],
            Front="What pumps blood %d?" % i, Back='The heart <img src="heart.png">')
    for i in range(4):
        add(col, "Basic (and reversed card)", "Cardio::Vessels", Front="Artery %d" % i,
            Back="Carries blood away %d" % i)
    for i in range(4):
        add(col, "Cloze", "Pharm", Text="Drug %d blocks {{c1::receptor}} and {{c2::channel}}" % i)


# ======================================================================
col_clean = new_col("clean")
populate_clean(col_clean)


def test2_clean_collection():
    col = col_clean
    before = fingerprint(col)
    report = mech.collection_doctor(col)
    assert report["findings"] == [], json.dumps(report["findings"], indent=1)
    assert report["healthy"] is True and report["counts"] == {"error": 0, "warn": 0, "info": 0}
    assert report["checks"] == list(mech.DOCTOR_CHECKS) and report["notesInScope"] == 20
    over = mech.collection_overview(col)
    assert over["notes"] == 20 and over["cards"] == 12 + 8 + 8, over
    assert over["cardsByQueue"]["new"] == 28 and over["media"]["files"] == 2
    names = [d["name"] for d in over["decks"]]
    assert names[:2] == ["Cardio", "Pharm"] and "Cardio::Heart" in names, names
    cardio = next(d for d in over["decks"] if d["name"] == "Cardio")
    assert cardio["total"] == 20 and cardio["new"] == 20 and cardio["suspended"] == 0, cardio
    types_ = {t["name"]: t for t in over["noteTypes"]}
    assert types_["Basic"]["notes"] == 12 and types_["Cloze"]["cloze"] is True
    default = next(p for p in over["presets"] if p["id"] == 1)
    assert default["deckCount"] >= 4 and default["newPerDay"] == 20
    assert over["scheduler"] == "v3" and over["ankiVersion"] and over["tags"] == 1
    assert over["decksTruncated"] is False and over["deckTotal"] == len(over["decks"])
    small = mech.collection_overview(col, limit=1)
    assert len(small["decks"]) == 1 and small["decksTruncated"] is True
    # every read-only action and every dry run: zero writes
    mech.leech_report(col)
    mech.workload_forecast(col, days=7)
    mech.find_duplicate_notes(col, "Front")
    mech.find_duplicate_notes(col, "Front", tag_duplicates=True, dry_run=True)
    mech.check_database(col, dry_run=True)
    mech.check_media(col, dry_run=True)
    mech.trash_unused_media(col, dry_run=True)
    mech.restore_trashed_media(col, dry_run=True)
    assert fingerprint(col) == before, "a read-only call or dry run wrote something"
    # checkDatabase on a clean collection: backup, ok, no schema change
    scm = col.db.scalar("select scm from col")
    result = mech.check_database(col)
    assert result["ok"] is True and result["problems"] == [], result
    assert os.path.isfile(result["backupPath"]) and result["backupPath"].endswith(".colpkg")
    assert result["schemaChanged"] is False and col.db.scalar("select scm from col") == scm
    assert result["undoEntry"] is None


# ---------------------------------------------------------------- planted
col_bad = new_col("planted")
populate_clean(col_bad)
P = {}


def plant(col):
    today = col.sched.today
    # emptyCards + cardsWithoutCloze: c1+c2 edited down to c1
    n = add(col, "Cloze", "Pharm", Text="{{c1::a}} {{c2::b}}")
    n["Text"] = "{{c1::a}} only"
    col.update_note(n)
    P["empty"] = n.id
    # missing media
    P["missingMedia"] = add(col, "Basic", "Cardio::Heart", Front="see", Back='<img src="gone.png">').id
    # unused media
    put_media(col, "orphan.png", b"o" * 64)
    # duplicates (same stripped first field)
    P["dup1"] = add(col, "Basic", "Cardio::Heart", Front="<b>Dup front</b>", Back="1").id
    P["dup2"] = add(col, "Basic", "Pharm", Front="Dup front", Back="2").id
    # leeches: by lapses and by tag
    n = add(col, "Basic", "Pharm", Front="hard one", Back="x")
    P["leechCard"] = n.card_ids()[0]
    col.db.execute("update cards set type = 2, queue = 2, due = ?, ivl = 3, lapses = 9, "
                   "reps = 12, factor = 1300 where id = ?", today + 3, P["leechCard"])
    n = add(col, "Basic", "Pharm", tags=["leech"], Front="tagged leech", Back="y")
    P["leechTagged"] = n.card_ids()[0]
    # broken clozes
    P["unbalanced"] = add(col, "Cloze", "Pharm", Text="{{c1::open never closed").id
    n = add(col, "Cloze", "Pharm", Text="{{c1::x}}")
    n["Text"] = "no cloze any more"
    col.update_note(n)
    P["noCloze"] = n.id
    n = add(col, "Cloze", "Pharm", Text="{{c1::p}} {{c2::q}}")
    col.db.execute("delete from cards where nid = ? and ord = 1", n.id)
    P["missingCloze"] = n.id
    # empty first field
    n = add(col, "Basic", "Pharm", Front="temp", Back="z")
    n["Front"] = "<br>&nbsp;"
    col.update_note(n)
    P["emptyFirst"] = n.id
    # large field: a base64-pasted image over 100 KB
    P["largeField"] = add(col, "Basic", "Pharm", Front="pic",
                          Back='<img src="data:image/png;base64,%s">' % ("A" * 110000)).id
    # large media (referenced, so it is not also unused)
    put_media(col, "big.png", b"b" * (2 * 1024 * 1024 + 10))
    add(col, "Basic", "Pharm", Front="big", Back='<img src="big.png">')
    # overdue review card
    n = add(col, "Basic", "Pharm", Front="late", Back="w")
    P["overdue"] = n.card_ids()[0]
    col.db.execute("update cards set type = 2, queue = 2, due = ?, ivl = 5 where id = ?",
                   today - 10, P["overdue"])
    # filtered deck holding cards
    fid = col.decks.new_filtered("Cram")
    deck = col.decks.get(fid)
    deck["terms"] = [["deck:Cardio::Vessels", 100, 0]]
    col.decks.save(deck)
    col.sched.rebuild_filtered_deck(fid)
    assert col.db.scalar("select count() from cards where did = ?", fid) == 8
    # empty decks: parent + child both empty, only the parent is listed
    col.decks.id("Empty::Child")
    # note types: an unused custom type and an unused import clone of Basic
    custom = col.models.new("My Custom")
    col.models.add_field(custom, col.models.new_field("Q"))
    tmpl = col.models.new_template("Card 1")
    tmpl["qfmt"], tmpl["afmt"] = "{{Q}}", "{{Q}}"
    col.models.add_template(custom, tmpl)
    col.models.add(custom)
    clone = col.models.copy(col.models.by_name("Basic"), add=False)
    clone["name"] = "Basic-1a2b3"
    col.models.add(clone)
    # unused tag: registered, then removed from its only note
    n = add(col, "Basic", "Pharm", tags=["ghosttag"], Front="ghost", Back="g")
    col.tags.bulk_remove([n.id], "ghosttag")
    # deck presets: Steep preset on Pharm, FSRS on
    conf = col.decks.add_config_returning_id("Steep")
    steep = col.decks.get_config(conf)
    steep["new"]["perDay"] = 100
    steep["rev"]["perDay"] = 200
    steep["rev"]["maxIvl"] = 100
    steep["new"]["delays"] = [1440.0]
    steep["desiredRetention"] = 0.7
    col.decks.update_config(steep)
    pharm = col.decks.get(col.decks.id("Pharm"))
    pharm["conf"] = conf
    col.decks.save(pharm)
    col.set_config("fsrs", True)
    cid = col.find_cards("deck:Pharm")[0]
    now = int(time.time() * 1000) - 10 ** 9
    col.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, "
                       "type) values (?, ?, -1, 3, 1, 1, 2500, 4000, 1)",
                       [(now + i, cid) for i in range(1000)])
    # database damage (raw SQL on a scratch collection)
    n = add(col, "Basic", "Pharm", Front="dmg1", Back="d")
    P["missingDeck"] = n.card_ids()[0]
    col.db.execute("update cards set did = 987654 where id = ?", P["missingDeck"])
    n = add(col, "Basic", "Pharm", Front="dmg2", Back="d")
    P["badOdid"] = n.card_ids()[0]
    col.db.execute("update cards set odid = ? where id = ?", col.decks.id("Pharm"), P["badOdid"])
    n = add(col, "Basic", "Pharm", Front="dmg3", Back="d")
    P["orphanCard"] = n.card_ids()[0]
    # point at a note id that can never exist (deleting the newest note would
    # let the next add_note reuse its id within the same millisecond)
    col.db.execute("update cards set nid = 123 where id = ?", P["orphanCard"])
    n = add(col, "Basic", "Pharm", Front="dmg7", Back="d")
    P["missingNotetype"] = n.id
    col.db.execute("update notes set mid = 777 where id = ?", n.id)
    n = add(col, "Basic", "Pharm", Front="dmg4", Back="d")
    P["fieldCount"] = n.id
    col.db.execute("update notes set flds = flds || char(31) || 'extra' where id = ?", n.id)
    n = add(col, "Basic", "Pharm", Front="dmg5", Back="d")
    P["missingTemplate"] = n.card_ids()[0]
    col.db.execute("update cards set ord = 5 where id = ?", P["missingTemplate"])
    n = add(col, "Basic", "Pharm", Front="dmg6", Back="d")
    P["dueHigh"] = n.card_ids()[0]
    col.db.execute("update cards set due = 2000000 where id = ?", P["dueHigh"])


plant(col_bad)

EXPECT = [
    # (check, kind, severity, planted sample)
    ("emptyCards", "emptyCards", "warn", lambda: P["empty"]),
    ("brokenClozes", "cardsWithoutCloze", "warn", lambda: P["empty"]),
    ("missingMedia", "missingMedia", "error", lambda: P["missingMedia"]),
    ("unusedMedia", "unusedMedia", "info", lambda: "orphan.png"),
    ("duplicateNotes", "duplicateNotes", "warn", lambda: P["dup2"]),
    ("leeches", "leeches", "warn", lambda: P["leechCard"]),
    ("brokenClozes", "unbalancedCloze", "warn", lambda: P["unbalanced"]),
    ("brokenClozes", "noClozeNumbers", "warn", lambda: P["noCloze"]),
    ("brokenClozes", "missingClozeCards", "warn", lambda: P["missingCloze"]),
    ("emptyFirstField", "emptyFirstField", "warn", lambda: P["emptyFirst"]),
    ("largeFields", "largeFields", "warn", lambda: P["largeField"]),
    ("largeMedia", "largeMedia", "info", lambda: "big.png"),
    ("overdue", "overdue", "info", lambda: P["overdue"]),
    ("filteredDecks", "cardsInFilteredDecks", "info", lambda: "Cram"),
    ("emptyDecks", "emptyDecks", "info", lambda: "Empty"),
    ("noteTypes", "unusedNoteTypes", "info", lambda: "My Custom"),
    ("noteTypes", "cloneNoteTypes", "info", lambda: "Basic-1a2b3"),
    ("unusedTags", "unusedTags", "info", lambda: "ghosttag"),
    ("deckPresets", "newVsReviewLimit", "warn", lambda: "Steep"),
    ("deckPresets", "maxIntervalShort", "info", lambda: "Steep"),
    ("deckPresets", "learningStepsDayFsrs", "warn", lambda: "Steep"),
    ("deckPresets", "retentionOutOfRange", "warn", lambda: "Steep"),
    ("deckPresets", "fsrsNotOptimized", "info", lambda: "Steep"),
    ("databaseIntegrity", "missingDeck", "error", lambda: P["missingDeck"]),
    ("databaseIntegrity", "badOdid", "error", lambda: P["badOdid"]),
    ("databaseIntegrity", "orphanCards", "error", lambda: P["orphanCard"]),
    ("databaseIntegrity", "fieldCountMismatch", "error", lambda: P["fieldCount"]),
    ("databaseIntegrity", "missingNotetype", "error", lambda: P["missingNotetype"]),
    ("databaseIntegrity", "missingTemplate", "error", lambda: P["missingTemplate"]),
    ("databaseIntegrity", "duePositionTooHigh", "warn", lambda: P["dueHigh"]),
]
UPSTREAM_FIXES = {"deleteDecks", "clearUnusedTags"}


def test3_planted_defects():
    before = fingerprint(col_bad)
    report = mech.collection_doctor(col_bad, sample_limit=500)
    assert fingerprint(col_bad) == before, "collectionDoctor wrote something"
    found = kinds(report)
    for check, kind, severity, sample in EXPECT:
        f = found.get((check, kind))
        assert f is not None, "missed %s/%s; got %s" % (check, kind, sorted(found))
        assert f["severity"] == severity, (kind, f["severity"])
        assert sample() in f["sampleIds"], (kind, sample(), f["sampleIds"])
        assert f["fix"] or f["manualHint"], kind
        if f["fix"]:
            action = f["fix"]["action"]
            assert action in core.PLUS_ACTIONS or action in UPSTREAM_FIXES, action
    assert found[("emptyDecks", "emptyDecks")]["sampleIds"] == ["Empty"]
    assert "Default" not in found[("emptyDecks", "emptyDecks")]["sampleIds"]
    unused_types = found[("noteTypes", "unusedNoteTypes")]["sampleIds"]
    assert "Basic (type in the answer)" not in unused_types, "pristine stock type flagged"
    assert found[("largeFields", "largeFields")]["summary"].find("1 contain base64") > 0
    order = [mech.SEVERITY_ORDER[f["severity"]] for f in report["findings"]]
    assert order == sorted(order) and report["healthy"] is False
    assert report["counts"]["error"] == 7, report["counts"]
    # sample capping
    capped = mech.collection_doctor(col_bad, checks=["databaseIntegrity"], sample_limit=0)
    assert all(f["sampleIds"] == [] and f["truncated"] for f in capped["findings"])
    # compact: the whole planted report stays small
    assert len(json.dumps(mech.collection_doctor(col_bad))) < 14000


def test4_scope_and_params():
    scoped = mech.collection_doctor(col_bad, deck_name="Cardio")
    found = kinds(scoped)
    assert ("missingMedia", "missingMedia") in found      # its note is in Cardio::Heart
    assert ("emptyFirstField", "emptyFirstField") not in found  # that note is in Pharm
    assert ("leeches", "leeches") not in found
    dup = found[("duplicateNotes", "duplicateNotes")]     # one member in scope is enough
    assert P["dup1"] in dup["sampleIds"]
    assert scoped["collectionWide"] == list(mech.COLLECTION_WIDE_CHECKS)
    assert found[("filteredDecks", "cardsInFilteredDecks")]["count"] == 8
    subset = mech.collection_doctor(col_bad, checks=["unusedTags", "emptyDecks"])
    assert subset["checks"] == ["emptyDecks", "unusedTags"]
    assert {f["check"] for f in subset["findings"]} == {"emptyDecks", "unusedTags"}
    raises("invalid_param", mech.collection_doctor, col_bad, checks=["nope"])
    raises("invalid_param", mech.collection_doctor, col_bad, checks=[])
    raises("invalid_param", mech.collection_doctor, col_bad, sample_limit=-1)
    raises("deck_not_found", mech.collection_doctor, col_bad, deck_name="No Such Deck")
    raises("invalid_param", mech.collection_overview, col_bad, limit=0)
    raises("invalid_param", mech.workload_forecast, col_bad, days=0)
    raises("invalid_param", mech.leech_report, col_bad, min_lapses=0)


def test5_find_duplicates():
    col = col_bad
    out = mech.find_duplicate_notes(col, "Front")
    group = next(g for g in out["groups"] if set(g["noteIds"]) == {P["dup1"], P["dup2"]})
    assert group["value"] == "Dup front" and out["undoEntry"] is None and "tag" not in out
    before = fingerprint(col)
    dry = mech.find_duplicate_notes(col, "Front", tag_duplicates=True, dry_run=True)
    assert dry["wouldTag"] == out["totalNotes"] and dry["undoEntry"] is None
    assert fingerprint(col) == before
    previous = col.undo_status().undo
    real = mech.find_duplicate_notes(col, "Front", tag_duplicates=True, undo_label="dupe sweep")
    assert real["tag"] == "duplicate" and real["tagged"] == out["totalNotes"]
    assert real["undoEntry"] == "Agent Connect: dupe sweep" == col.undo_status().undo
    assert "duplicate" in col.get_note(P["dup2"]).tags
    again = mech.find_duplicate_notes(col, "Front", tag_duplicates=True)
    assert again["tagged"] == 0 and again["undoEntry"] is None
    assert again["alreadyTagged"] == out["totalNotes"]
    col.undo()  # ONE undo removes every tag and exposes the previous entry
    assert "duplicate" not in col.get_note(P["dup2"]).tags
    assert "duplicate" not in col.get_note(P["dup1"]).tags
    assert col.undo_status().undo == previous
    scoped = mech.find_duplicate_notes(col, "Front", search="deck:Pharm")
    assert all(set(g["noteIds"]) != {P["dup1"], P["dup2"]} for g in scoped["groups"])
    capped = mech.find_duplicate_notes(col, "Front", limit=1)
    assert len(capped["groups"]) <= 1
    raises("invalid_param", mech.find_duplicate_notes, col, "")
    raises("invalid_param", mech.find_duplicate_notes, col, "Front", search="deck:(")


def test6_leeches_and_forecast():
    col = col_bad
    out = mech.leech_report(col)
    ids = [c["cardId"] for c in out["cards"]]
    assert ids[0] == P["leechCard"] and P["leechTagged"] in ids, ids
    top = out["cards"][0]
    assert top["lapses"] == 9 and top["deck"] == "Pharm" and top["tagged"] is False
    assert top["fields"] == {"Front": "hard one", "Back": "x"} and top["easePct"] == 130
    assert out["threshold"] == {"minLapses": None, "perPreset": True}
    assert next(c for c in out["cards"] if c["cardId"] == P["leechTagged"])["tagged"] is True
    assert mech.leech_report(col, min_lapses=10)["cards"][0]["cardId"] == P["leechTagged"]
    assert mech.leech_report(col, limit=1)["truncated"] is True
    assert mech.leech_report(col, deck_name="Cardio")["total"] == 0
    # forecast on its own collection
    fc = new_col("forecast")
    today = fc.sched.today
    cards = []
    for i in range(6):
        cards.append(add(fc, "Basic", "F", Front="f%d" % i, Back="b").card_ids()[0])
    for cid, queue, due in ((cards[0], 2, today), (cards[1], 2, today + 3),
                            (cards[2], 2, today - 2), (cards[3], 3, today + 1)):
        fc.db.execute("update cards set type = 2, queue = ?, due = ?, ivl = 1 where id = ?",
                      queue, due, cid)
    fc.db.execute("update cards set type = 1, queue = 1, due = ? where id = ?",
                  int(time.time()) + 60, cards[4])
    out = mech.workload_forecast(fc, days=5)
    assert out["review"] == [1, 0, 0, 1, 0] and out["learning"] == [1, 1, 0, 0, 0], out
    assert out["overdue"] == {"review": 1, "learning": 0} and out["total"] == 5
    assert len(out["startDate"]) == 10 and out["days"] == 5
    fc.close()


def test7_check_database():
    col = col_bad
    before = fingerprint(col)
    dry = mech.check_database(col, dry_run=True)
    assert fingerprint(col) == before
    predicted = {f["kind"] for f in dry["predicted"]}
    assert {"missingDeck", "badOdid", "orphanCards", "fieldCountMismatch", "missingTemplate",
            "missingNotetype", "missingClozeCards"} <= predicted, predicted
    assert dry["fullSyncLikely"] is True and dry["wouldBackup"] is True
    col.db.execute("update col set ls = ?", col.db.scalar("select max(scm, mod) from col") + 1)
    assert mech.check_database(col, dry_run=True)["fullSyncRequiredNow"] is False
    # a predicted full sync needs the user's explicit yes (rev 24 review);
    # the refusal writes nothing and takes no backup
    backups = os.path.join(os.path.dirname(col.path), "backups")
    n_backups = len(os.listdir(backups)) if os.path.isdir(backups) else 0
    pre = fingerprint(col)
    try:
        mech.check_database(col)
        raise AssertionError("expected a full-sync refusal")
    except core.PlusError as err:
        assert str(err).startswith("[validation_error] ") and "acceptFullSync" in str(err)
    assert fingerprint(col) == pre
    assert (len(os.listdir(backups)) if os.path.isdir(backups) else 0) == n_backups
    result = mech.check_database(col, accept_full_sync=True)
    assert os.path.isfile(result["backupPath"]) and result["backupCreated"] is True
    assert result["ok"] is False and len(result["problems"]) >= 5, result
    assert result["schemaChanged"] is True and result["fullSyncRequired"] is True
    after = kinds(mech.collection_doctor(col, checks=["databaseIntegrity", "brokenClozes"]))
    for kind in ("missingDeck", "badOdid", "orphanCards", "fieldCountMismatch",
                 "missingTemplate", "missingNotetype"):
        assert ("databaseIntegrity", kind) not in after, kind
    assert ("brokenClozes", "missingClozeCards") not in after


def test8_check_media():
    col = new_col("media")
    put_media(col, "bad:name.png", b"bad" * 10)
    put_media(col, "loose.png", b"l" * 30)
    put_media(col, "empty.png", b"")
    os.makedirs(os.path.join(col.media.dir(), "sub"))
    n = add(col, "Basic", "M", Front='<img src="bad:name.png">', Back='<img src="nope.png">')
    add(col, "Basic", "M", Front="plain", Back="x")
    inline = add(col, "Basic", "M", Front="pasted",
                 Back='<img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==">')
    before = fingerprint(col)
    dry = mech.check_media(col, dry_run=True)
    assert fingerprint(col) == before
    assert dry["missing"] == ["nope.png"] and dry["missingNoteIds"] == [n.id]
    assert dry["unused"] == ["loose.png"] and dry["unusedBytes"] == 30
    assert dry["wouldRename"] == ["bad:name.png"] and dry["subfolders"] == ["sub"]
    assert dry["emptyFiles"] == 1 and dry["undoEntry"] is None
    assert dry["wouldExtractInlineNotes"] == 1 and dry["missingCount"] == 1
    real = mech.check_media(col)
    assert "nope.png" in real["missing"] and real["unused"] == ["loose.png"], real
    assert real["renamed"] == [{"from": "bad:name.png", "to": "badname.png"}], real
    assert real["notesModified"] == 2 and real["schemaChanged"] is False, real
    assert "data:" not in col.get_note(inline.id)["Back"], "inline image not extracted"
    assert "badname.png" in col.get_note(n.id)["Front"]
    assert col.undo_status().undo == "", "Anki's media check is documented to clear undo"
    col.close()


def test9_media_trash():
    col = new_col("trash")
    put_media(col, "used.png", b"u" * 10)
    put_media(col, "a.png", b"a" * 100)
    put_media(col, "b.png", b"b" * 200)
    put_media(col, "_tmpl.css", b"x")
    add(col, "Basic", "T", Front='<img src="used.png">', Back="x")
    raises("validation_error", mech.trash_unused_media, col, names=["a.png", "used.png"])
    raises("validation_error", mech.trash_unused_media, col, names=["_tmpl.css"])
    raises("invalid_param", mech.trash_unused_media, col, names=["../collection.anki2"])
    raises("invalid_param", mech.trash_unused_media, col, names="a.png")
    assert sorted(os.listdir(col.media.dir())) == ["_tmpl.css", "a.png", "b.png", "used.png"]
    before = fingerprint(col)
    dry = mech.trash_unused_media(col, names=["a.png", "ghost.png"], dry_run=True)
    assert dry["wouldTrash"] == ["a.png"] and dry["bytes"] == 100 and dry["count"] == 1
    assert dry["skipped"] == [{"name": "ghost.png", "reason": "not in the media folder"}]
    every = mech.trash_unused_media(col, dry_run=True)
    assert every["wouldTrash"] == ["a.png", "b.png"] and every["bytes"] == 300
    assert fingerprint(col) == before
    add(col, "Basic", "T", Front="undo marker", Back="y")
    undo = col.undo_status()
    real = mech.trash_unused_media(col)
    assert real["trashed"] == ["a.png", "b.png"] and real["trashedCount"] == 2
    assert real["bytes"] == 300 and real["notMoved"] == [] and real["undoEntry"] is None
    assert sorted(os.listdir(real["trashFolder"])) == ["a.png", "b.png"]
    assert col.undo_status().undo == undo.undo and col.undo_status().last_step == undo.last_step
    assert mech.collection_doctor(col, checks=["unusedMedia"])["findings"] == []
    # restore, with a name clash on b.png
    put_media(col, "b.png", b"DIFFERENT")
    dry = mech.restore_trashed_media(col, dry_run=True)
    assert dry["wouldRestore"] == ["a.png", "b.png"] and dry["conflicts"] == ["b.png"]
    out = mech.restore_trashed_media(col)
    assert out["stillInTrash"] == 0 and "a.png" in out["restored"], out
    assert len(out["renamedOnConflict"]) == 1 and out["renamedOnConflict"][0]["from"] == "b.png"
    clash = out["renamedOnConflict"][0]["to"]
    with open(os.path.join(col.media.dir(), clash), "rb") as handle:
        assert handle.read() == b"b" * 200
    with open(os.path.join(col.media.dir(), "b.png"), "rb") as handle:
        assert handle.read() == b"DIFFERENT"
    empty = mech.restore_trashed_media(col)
    assert empty["restoredCount"] == 0 and empty["undoEntry"] is None
    col.close()


NEW_ACTIONS = ["collectionOverview", "collectionDoctor", "findDuplicateNotes", "leechReport",
               "checkDatabase", "checkMedia", "trashUnusedMedia", "restoreTrashedMedia",
               "workloadForecast"]
WRITERS = {"findDuplicateNotes", "checkDatabase", "checkMedia", "trashUnusedMedia",
           "restoreTrashedMedia"}


class Host(plus.PlusMixin):
    def __init__(self, col):
        self._col = col

    def collection(self):
        return self._col


def test10_lockstep():
    acts = core.PLUS_ACTIONS
    at = acts.index(NEW_ACTIONS[0])
    assert acts[at:at + len(NEW_ACTIONS)] == NEW_ACTIONS and acts[-1] == "plusInfo"
    assert len(acts) == EXPECTED.ACTIONS
    for name in NEW_ACTIONS:
        assert core.PLUS_ACTION_SUMMARIES[name].strip() and core.PLUS_ACTION_RETURNS[name].strip()
        assert (name in core.PLUS_ACTION_PRESERVES) == (name in WRITERS), name
    recipe = next(r for r in core.PLUS_RECIPES if r["name"] == "collection checkup")
    assert recipe["example"]["action"] == "collectionDoctor"
    assert "%d Agent Connect actions" % EXPECTED.ACTIONS in core.PLUS_ERROR_PREFIX_NOTE
    for path, needle in (("README.md", "**%d new actions**" % EXPECTED.ACTIONS),
                         ("SPEC.md", "## 37. Collection doctor"),
                         ("skills/anki-bulk-cards/SKILL.md", "## Collection checkup")):
        with open(os.path.join(REPO, path), encoding="utf-8") as handle:
            text = handle.read()
        assert needle in text, (path, needle)
        if path == "README.md":
            for name in NEW_ACTIONS:
                assert "| `%s` |" % name in text, name
    with open(os.path.join(REPO, "connect_plus", "__init__.py"), encoding="utf-8") as handle:
        init = handle.read()
    for name in ("collectionOverview", "collectionDoctor", "leechReport", "workloadForecast"):
        assert "'%s'" % name in init.split("BACKGROUND_ACTIONS = frozenset((")[1].split("))")[0]
    host = Host(col_clean)
    util_mod = sys.modules[PKG + ".util"]
    original = util_mod.setting
    util_mod.setting = lambda key: util_mod.DEFAULT_CONFIG[key]  # headless: no addonManager
    try:
        info = host.plusInfo()
    finally:
        util_mod.setting = original
    docs = info["actionDocs"]
    assert docs["collectionDoctor"]["params"] == "deckName=null, checks=null, sampleLimit=20"
    assert docs["trashUnusedMedia"]["params"] == "names=null, dryRun=false, limit=100"
    assert "preserves" in docs["checkMedia"] and "preserves" not in docs["collectionOverview"]
    # every wrapper once, through the plus_api envelope
    assert host.collectionOverview(limit=5)["notes"] == 20
    assert host.collectionDoctor(checks=["emptyCards"])["findings"] == []
    assert host.findDuplicateNotes("Front")["totalGroups"] == 0
    assert host.leechReport()["total"] == 0
    assert host.workloadForecast(days=3)["days"] == 3
    assert host.checkDatabase(dryRun=True)["dryRun"] is True
    assert host.checkMedia(dryRun=True)["dryRun"] is True
    assert host.trashUnusedMedia(dryRun=True)["count"] == 0
    assert host.restoreTrashedMedia(dryRun=True)["count"] == 0
    try:
        host.collectionDoctor(deckName="nope")
    except Exception as e:
        assert str(e).startswith("[deck_not_found] "), str(e)
    else:
        raise AssertionError("expected deck_not_found")
    try:
        host.leechReport(bogus=1)
    except Exception as e:
        assert str(e).startswith("[invalid_param] "), str(e)
    else:
        raise AssertionError("expected invalid_param")


for name, fn in [("2  clean collection: zero findings, zero writes", test2_clean_collection),
                 ("3  planted defects: every check finds its defect", test3_planted_defects),
                 ("4  scope, subsets, refusals", test4_scope_and_params),
                 ("5  findDuplicateNotes + one-undo tagging", test5_find_duplicates),
                 ("6  leechReport + workloadForecast", test6_leeches_and_forecast),
                 ("7  checkDatabase: backup, problems, full-sync truth", test7_check_database),
                 ("8  checkMedia: dry prediction vs real mutation", test8_check_media),
                 ("9  media trash + restore", test9_media_trash),
                 ("10 lockstep: registries, docs, wrappers", test10_lockstep)]:
    run(name, fn)

for c in (col_clean, col_bad):
    try:
        c.close()
    except Exception:
        pass
failed = [n for n, ok in RESULTS if not ok]
print("%d/%d passed" % (len(RESULTS) - len(failed), len(RESULTS)))
sys.exit(1 if failed else 0)
