# Headless verification for SPEC 38 — tuning and restructuring (tuning track):
#
#   deckPresetReport, updateDeckPreset, assignDeckPreset, createDeckPreset,
#   fsrsOptimize (+ fsrsJobStatus), fsrsSimulate, noteTypeReport, changeNoteType
#
# Review history for the optimizer and simulator is synthesized as raw revlog
# rows in a scratch collection. Refusal paths are tested hard: full-sync and
# AnkiHub guards, unknown/out-of-range preset keys, filtered decks, data-loss
# warnings, and dry runs that write nothing (backend undo bytes, col.mod and
# the touched tables byte-identical).
#
# Run with: <anki-venv>/bin/python headless_tuning_test.py
#
# Uses a FRESH scratch collection; never touches ~/Library/Application Support/Anki2/.

import _suite_expected as EXPECTED
import concurrent.futures
import importlib
import math
import os
import random
import shutil
import sys
import tempfile
import time
import traceback
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(os.environ.get("ANCP_TEST_SCRATCH") or tempfile.mkdtemp(prefix="ancp_tune_"),
                       "tuning_suite")
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), "scratch dir must not be under ~/Library"
assert "Anki2" not in SCRATCH
if os.path.exists(SCRATCH):
    shutil.rmtree(SCRATCH)
os.makedirs(SCRATCH)
sys.dont_write_bytecode = True

# tuning.py imports core relatively: load both through a synthetic package
# (no __init__, no aqt), then verify purity
PKG = "ancp_tuning_pkg"
pkg = types.ModuleType(PKG)
pkg.__path__ = [os.path.join(REPO, "connect_plus")]
pkg.__package__ = PKG
sys.modules[PKG] = pkg
tuning = importlib.import_module(PKG + ".tuning")
core = sys.modules[PKG + ".core"]
assert "aqt" not in sys.modules, "tuning.py (or its imports) pulled in aqt"
assert not any(m.startswith("PyQt6") for m in sys.modules), "tuning.py pulled in PyQt6"

import anki.lang
anki.lang.set_lang("en_US")
from anki import deck_config_pb2
from anki.collection import Collection
from anki.decks import DeckId

RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append((name, True, ""))
        print("PASS  %s" % name, flush=True)
    except Exception:
        RESULTS.append((name, False, traceback.format_exc()))
        print("FAIL  %s" % name, flush=True)
        print(traceback.format_exc(), flush=True)


def new_col(name):
    return Collection(os.path.join(SCRATCH, name + ".anki2"))


def add_basic(col, deck, n, prefix="q", model="Basic"):
    m = col.models.by_name(model)
    did = col.decks.id(deck)
    out = []
    for i in range(n):
        note = col.new_note(m)
        note[note.keys()[0]] = "%s%d" % (prefix, i)
        note[note.keys()[1]] = "a%d" % i
        col.add_note(note, did)
        out.append(note.id)
    return out


def synth_reviews(col, cids, reviews_per_card=6, seed=7):
    """Plausible FSRS-trainable history as raw revlog rows (scratch only):
    a learning step, then review intervals that grow on success and lapse on
    failure under an exponential forgetting model. Cards become review cards."""
    rng = random.Random(seed)
    now = int(time.time() * 1000)
    day = 86400000
    rows, used, updates = [], set(), []

    def rid(ts):
        while ts in used:
            ts += 1
        used.add(ts)
        return ts
    for cid in cids:
        t = now - rng.randint(200, 400) * day
        stab = rng.uniform(0.5, 3.0)
        first = rng.choices([1, 2, 3, 4], [0.15, 0.1, 0.65, 0.1])[0]
        rows.append((rid(t), cid, -1, first, -600 if first < 3 else 1, 0, 0, 8000, 0))
        if first == 1:
            stab *= 0.5
            t += 600000
            rows.append((rid(t), cid, -1, 3, 1, -600, 0, 6000, 0))
        ivl, last = max(1, round(stab)), t
        for _ in range(reviews_per_card - 1):
            t = last + ivl * day + rng.randint(-3600, 3600) * 1000
            if t >= now - day:
                break
            if rng.random() < math.exp(math.log(0.9) * ((t - last) / day) / stab):
                ease = rng.choices([2, 3, 4], [0.1, 0.8, 0.1])[0]
                stab *= {2: 1.2, 3: 2.3, 4: 3.2}[ease] * rng.uniform(0.8, 1.2)
                new = max(1, round(stab))
                rows.append((rid(t), cid, -1, ease, new, ivl, 2500, 9000, 1))
            else:
                stab = max(0.3, stab * 0.3)
                new = max(1, round(stab))
                rows.append((rid(t), cid, -1, 1, -600, ivl, 2500, 15000, 1))
                rows.append((rid(t + 600000), cid, -1, 3, new, -600, 2500, 5000, 2))
            ivl, last = new, t
        updates.append((ivl, col.sched.today + 1, cid))
    col.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) "
                       "values (?,?,?,?,?,?,?,?,?)", rows)
    col.db.executemany("update cards set type=2, queue=2, ivl=?, due=?, factor=2500 where id=?",
                       updates)
    return len(rows)


def undo_bytes(col):
    return col._backend.get_undo_status().SerializeToString()


def snapshot(col):
    """Everything a dry run must leave byte-identical."""
    return (undo_bytes(col), col.db.scalar("select mod from col"),
            col.db.scalar("select scm from col"),
            col.db.all("select * from deck_config order by id"),
            col.db.all("select * from decks order by id"),
            col.db.all("select id, mid, mod, flds, tags from notes order by id"),
            col.db.all("select id, nid, did, ord, mod, type, queue, due, ivl, data from cards order by id"),
            col.db.scalar("select count() from revlog"))


def code_of(fn):
    try:
        fn()
    except Exception as err:
        msg = str(err)
        assert msg.startswith("["), "unprefixed error: %r" % msg
        return msg.split("] ", 1)[0].lstrip("[")
    raise AssertionError("expected an exception")


def message_of(fn):
    try:
        fn()
    except Exception as err:
        return str(err)
    raise AssertionError("expected an exception")


# ============================================================================
# shared fixture: presets/decks collection
# ============================================================================
col = new_col("presets")
add_basic(col, "A", 150)
add_basic(col, "A::Sub", 5, "s")
add_basic(col, "B", 5, "b")
synth_reviews(col, col.db.list("select id from cards where did = ?", col.decks.id_for_name("A")))
# a filtered deck
_fd = col.sched.get_or_create_filtered_deck(DeckId(0))
_fd.name = "F"
_fd.config.search_terms[0].search = "deck:B"
FILTERED_ID = int(col.sched.add_or_update_filtered_deck(_fd).id)
# deck B carries its own deck-level limits (incl. a stale today-only one): a
# Save that targets it must pass them back byte-identically
_b = col.decks.by_name("B")
_b["reviewLimit"] = 77
_b["newLimit"] = 3
_b["reviewLimitToday"] = {"limit": 9, "today": col.sched.today - 3}
col.decks.save(_b)


def preset(name):
    return tuning.resolve_preset(col, preset_name=name)


# ============================================================================
# 1 — deckPresetReport
# ============================================================================
def test1_report():
    for i in range(22):
        col.decks.id("Many::D%02d" % i)
    r = tuning.deck_preset_report(col)
    assert r["fsrsEnabled"] is False and r["total"] == len(r["presets"]) == 1, r["total"]
    row = r["presets"][0]
    assert row["name"] == "Default" and row["id"] == 1
    for key in tuning.PRESET_KEYS:
        if key != "fsrsParams":
            assert key in row, key
    assert row["fsrsParamsCount"] == 0 and row["fsrsParamsVersion"] is None
    assert "fsrsParams" not in row
    assert row["decks"]["total"] >= 26 and len(row["decks"]["names"]) == tuning.LIST_CAP
    assert row["decks"]["truncated"] is True
    assert "F" not in row["decks"]["names"]  # filtered decks have no preset
    assert r["supportedKeys"] == list(tuning.PRESET_KEYS)
    assert row["desiredRetention"] == 0.9 and row["learningSteps"] == [1.0, 10.0]
    assert row["newCardGatherPriority"] == "deck" and row["leechAction"] in tuning.LEECH
    with_params = tuning.deck_preset_report(col, include_params=True)["presets"][0]
    assert with_params["fsrsParams"] == []
    assert code_of(lambda: tuning.deck_preset_report(col, include_params=1)) == "invalid_param"


# ============================================================================
# 2 — updateDeckPreset: refusals, dry run zero-write, diff, undo, no-op
# ============================================================================
def test2_update():
    msg = message_of(lambda: tuning.update_deck_preset(col, preset_name="Default",
                                                       set_values={"newPerDay": 5, "nope": 1}))
    assert msg.startswith("[invalid_param]") and "nope" in msg and "desiredRetention" in msg, msg
    bad = [{"desiredRetention": 0.5}, {"desiredRetention": 0.995}, {"desiredRetention": True},
           {"newPerDay": -1}, {"newPerDay": 1.5}, {"newPerDay": True}, {"reviewsPerDay": 100000},
           {"learningSteps": [1, -2]}, {"learningSteps": "1m 10m"}, {"relearningSteps": [0]},
           {"maximumInterval": 0}, {"buryNew": 1}, {"newCardSortOrder": "sideways"},
           {"fsrsParams": [0.1] * 5}, {"fsrsParams": [float("nan")] * 21}, {}]
    for values in bad:
        assert code_of(lambda: tuning.update_deck_preset(col, preset_name="Default",
                                                         set_values=values)) == "invalid_param", values
    assert code_of(lambda: tuning.update_deck_preset(col, set_values={"newPerDay": 1})) == "invalid_param"
    assert code_of(lambda: tuning.update_deck_preset(col, preset_id=1, preset_name="Default",
                                                     set_values={"newPerDay": 1})) == "invalid_param"
    assert code_of(lambda: tuning.update_deck_preset(col, preset_name="Nope",
                                                     set_values={"newPerDay": 1})) == "not_found"
    assert code_of(lambda: tuning.update_deck_preset(col, preset_id=999,
                                                     set_values={"newPerDay": 1})) == "not_found"

    want = {"newPerDay": 7, "desiredRetention": 0.85, "learningSteps": [1, 10, 60],
            "buryNew": True, "newCardGatherPriority": "randomNotes"}
    snap = snapshot(col)
    dry = tuning.update_deck_preset(col, preset_name="default", set_values=want, dry_run=True)
    assert snapshot(col) == snap, "dry run wrote something"
    assert dry["undoEntry"] is None and dry["presetId"] == 1
    keys = [c["key"] for c in dry["wouldChange"]]
    assert keys == ["newPerDay", "learningSteps", "desiredRetention", "buryNew",
                    "newCardGatherPriority"], keys
    assert dry["wouldChange"][0] == {"key": "newPerDay", "old": 20, "new": 7}

    decks_before = col.db.all("select * from decks order by id")
    real = tuning.update_deck_preset(col, preset_name="Default", set_values=want)
    assert real["changed"] == dry["wouldChange"], (real["changed"], dry["wouldChange"])
    assert real["undoEntry"] == tuning.UNDO_UPDATE_PRESET == col.undo_status().undo
    assert col.db.all("select * from decks order by id") == decks_before, \
        "a preset save changed a deck row (limits/assignment)"
    conf = col.decks.get_config(1)
    assert conf["new"]["perDay"] == 7 and conf["new"]["delays"] == [1, 10, 60]
    assert abs(conf["desiredRetention"] - 0.85) < 1e-6 and conf["new"]["bury"] is True

    # no-op: nothing written, no undo entry
    step = undo_bytes(col)
    noop = tuning.update_deck_preset(col, preset_name="Default", set_values={"newPerDay": 7})
    assert noop == {"presetId": 1, "name": "Default", "changed": [], "undoEntry": None}
    assert undo_bytes(col) == step

    # one undo restores the whole preset
    col.undo()
    assert col.decks.get_config(1)["new"]["perDay"] == 20
    assert snapshot(col)[3] == snap[3], "undo did not restore deck_config byte-identically"

    # custom label + fsrsParams set and clear
    params = [round(0.1 + i / 10, 3) for i in range(21)]
    r = tuning.update_deck_preset(col, preset_id=1, set_values={"fsrsParams": params},
                                  undo_label="try params")
    assert r["undoEntry"] == "Agent Connect: try params" == col.undo_status().undo
    assert preset("Default").config.fsrs_params_6 and len(preset("Default").config.fsrs_params_6) == 21
    r = tuning.update_deck_preset(col, preset_id=1, set_values={"fsrsParams": []})
    assert tuning.deck_preset_report(col)["presets"][0]["fsrsParamsCount"] == 0
    col.undo()
    col.undo()

    # the justification, pinned: the legacy call upstream saveDeckConfig makes
    # wipes Anki's undo history; this action's Save is undoable
    tuning.update_deck_preset(col, preset_id=1, set_values={"newPerDay": 21})
    assert col.undo_status().undo == tuning.UNDO_UPDATE_PRESET
    legacy = col.decks.get_config(1)
    legacy["new"]["perDay"] = 22
    col.decks.update_config(legacy)
    assert col.undo_status().undo == "", "legacy config save no longer wipes undo: re-check SPEC 38"
    tuning.update_deck_preset(col, preset_id=1, set_values={"newPerDay": 20})


# ============================================================================
# 3 — createDeckPreset
# ============================================================================
def test3_create():
    snap = snapshot(col)
    dry = tuning.create_deck_preset(col, "Cram", dry_run=True)
    assert snapshot(col) == snap
    assert dry["wouldCreate"] == "Cram" and dry["clonedFrom"] is None and dry["undoEntry"] is None
    decks_before = col.db.all("select * from decks order by id")
    r = tuning.create_deck_preset(col, "Cram")
    assert r["undoEntry"] == tuning.UNDO_CREATE_PRESET == col.undo_status().undo
    assert r["settings"] == dry["settings"]
    assert col.db.all("select * from decks order by id") == decks_before, "create assigned a deck"
    assert preset("Cram").id == r["presetId"]
    # name collisions (case-insensitive), bad names
    assert code_of(lambda: tuning.create_deck_preset(col, "cram")) == "duplicate"
    assert code_of(lambda: tuning.create_deck_preset(col, "Default", dry_run=True)) == "duplicate"
    for bad in ("", " x", "x ", 5, None):
        assert code_of(lambda: tuning.create_deck_preset(col, bad)) == "invalid_param", bad
    # clone carries the source's settings
    tuning.update_deck_preset(col, preset_name="Cram", set_values={"newPerDay": 99})
    clone = tuning.create_deck_preset(col, "Cram 2", clone_from_name="Cram")
    assert clone["clonedFrom"] == "Cram" and clone["settings"]["newPerDay"] == 99
    assert code_of(lambda: tuning.create_deck_preset(col, "X", clone_from_id=4242)) == "not_found"
    col.undo()  # Cram 2
    assert code_of(lambda: preset("Cram 2")) == "not_found"
    # odd names still produce a valid preset search
    odd = tuning.create_deck_preset(col, 'Odd "q" *_x')
    search = tuning._search_for_preset(col, 'Odd "q" *_x')
    assert col.find_cards(search) == [], search  # parses, and matches no deck yet
    col.undo()


# ============================================================================
# 4 — assignDeckPreset
# ============================================================================
def test4_assign():
    cram = preset("Cram").id
    assert code_of(lambda: tuning.assign_deck_preset(col, deck_names=["F"], preset_id=cram)) \
        == "validation_error"
    assert code_of(lambda: tuning.assign_deck_preset(col, deck_ids=[FILTERED_ID], preset_id=cram,
                                                     dry_run=True)) == "validation_error"
    assert code_of(lambda: tuning.assign_deck_preset(col, deck_names=["Nope"], preset_id=cram)) \
        == "deck_not_found"
    assert code_of(lambda: tuning.assign_deck_preset(col, deck_names=["A"], deck_ids=[1],
                                                     preset_id=cram)) == "invalid_param"
    assert code_of(lambda: tuning.assign_deck_preset(col, deck_names=[], preset_id=cram)) \
        == "invalid_param"
    snap = snapshot(col)
    dry = tuning.assign_deck_preset(col, deck_names=["A"], preset_id=cram, include_subdecks=True,
                                    dry_run=True)
    assert snapshot(col) == snap
    assert [c["deck"] for c in dry["wouldAssign"]] == ["A", "A::Sub"], dry
    b_row = col.db.all("select * from decks where id = ?", col.decks.id_for_name("B"))
    real = tuning.assign_deck_preset(col, deck_names=["A"], preset_id=cram, include_subdecks=True)
    assert real["allLanded"] is True and real["undoEntry"] == tuning.UNDO_ASSIGN_PRESET
    assert [c["deck"] for c in real["assigned"]] == ["A", "A::Sub"]
    assert col.decks.get(col.decks.id_for_name("A::Sub"))["conf"] == cram
    assert col.db.all("select * from decks where id = ?", col.decks.id_for_name("B")) == b_row
    # already using it: data no-op
    step = undo_bytes(col)
    again = tuning.assign_deck_preset(col, deck_names=["A"], preset_id=cram)
    assert again["assigned"] == [] and again["undoEntry"] is None and again["alreadyUsing"] == ["A"]
    assert undo_bytes(col) == step
    # several decks, one undo restores all
    two = tuning.assign_deck_preset(col, deck_names=["B", "Many::D00"], preset_name="Cram")
    assert len(two["assigned"]) == 2 and col.undo_status().undo == tuning.UNDO_ASSIGN_PRESET
    col.undo()
    assert col.decks.get(col.decks.id_for_name("B"))["conf"] == 1
    assert col.db.all("select * from decks where id = ?", col.decks.id_for_name("B")) == b_row
    col.undo()  # back to Default for A + A::Sub
    assert col.decks.get(col.decks.id_for_name("A"))["conf"] == 1
    # moving a deck to a preset with a different new-card INSERTION order
    # re-positions its new cards (Anki's Save does this; documented in preserves)
    rnd = tuning.create_deck_preset(col, "RandomInsert")
    proto = deck_config_pb2.DeckConfig()
    proto.CopyFrom(preset("RandomInsert"))
    proto.config.new_card_insert_order = 1
    tuning._save_configs(col, [proto])
    add_basic(col, "N", 30, "n")
    nid_deck = col.decks.id_for_name("N")
    before = col.db.list("select due from cards where did = ? order by id", nid_deck)
    tuning.assign_deck_preset(col, deck_names=["N"], preset_id=rnd["presetId"])
    after = col.db.list("select due from cards where did = ? order by id", nid_deck)
    assert before != after and len(set(after)) == len(after), "expected a re-positioning"


# ============================================================================
# 5 — fsrsOptimize (core halves: plan, compute, apply)
# ============================================================================
def test5_optimize():
    assert code_of(lambda: tuning.fsrs_optimize_plan(col)) == "invalid_param"
    assert code_of(lambda: tuning.fsrs_optimize_plan(col, preset_id=1, all_presets=True)) \
        == "invalid_param"
    plan = tuning.fsrs_optimize_plan(col, preset_name="Default")
    item = plan["presets"][0]
    assert item["search"] == "preset:Default -is:suspended", item["search"]
    assert item["currentParams"] == [] and item["relearningSteps"] == 1
    assert len(plan["defaultParams"]) == tuning.FSRS_PARAM_COUNT

    snap = snapshot(col)
    results = tuning.fsrs_optimize_compute(col, plan)
    assert snapshot(col) == snap, "the optimizer/evaluation wrote something"
    row = results[0]
    assert row["reviewCount"] > 500 and len(row["newParams"]) == tuning.FSRS_PARAM_COUNT, row
    ev = row["evaluation"]
    assert ev["currentIs"] == "fsrs_defaults"
    assert ev["new"]["logLoss"] < ev["current"]["logLoss"], ev
    assert row["decision"] == "apply"

    # apply=false: decision reported, nothing written
    out = tuning.fsrs_optimize_apply(col, plan, [dict(row)], apply=False, force=False)
    assert out["applied"] == [] and out["undoEntry"] is None and out["presets"][0]["applied"] is False
    assert "_new" not in out["presets"][0]
    assert snapshot(col) == snap

    # apply=true: params land, one undo entry, undo restores
    out = tuning.fsrs_optimize_apply(col, plan, tuning.fsrs_optimize_compute(col, plan),
                                     apply=True, force=False)
    assert out["applied"] == [1] and out["undoEntry"] == tuning.UNDO_FSRS_OPTIMIZE
    landed = [round(p, 4) for p in preset("Default").config.fsrs_params_6]
    assert landed == out["presets"][0]["newParams"], (landed, out["presets"][0]["newParams"])
    assert col.undo_status().undo == tuning.UNDO_FSRS_OPTIMIZE

    # re-optimizing with the new params as current: anki keeps them or finds
    # equal/better; never 'apply' of worse params without force
    plan2 = tuning.fsrs_optimize_plan(col, preset_id=1)
    res2 = tuning.fsrs_optimize_compute(col, plan2)
    if res2[0]["decision"] == "apply":
        assert res2[0]["evaluation"]["new"]["logLoss"] < res2[0]["evaluation"]["current"]["logLoss"]
    col.undo()
    assert list(preset("Default").config.fsrs_params_6) == []

    # worse params are not applied unless force=true
    plan3 = tuning.fsrs_optimize_plan(col, preset_id=1)
    res3 = tuning.fsrs_optimize_compute(col, plan3)
    worse = dict(res3[0], decision="keep_current", _new=[0.5] * 21)
    out = tuning.fsrs_optimize_apply(col, plan3, [dict(worse)], apply=True, force=False)
    assert out["applied"] == [] and out["undoEntry"] is None
    out = tuning.fsrs_optimize_apply(col, plan3, [dict(worse)], apply=True, force=True,
                                     undo_label="forced")
    assert out["applied"] == [1] and out["undoEntry"] == "Agent Connect: forced"
    col.undo()

    # the preset changed while the optimizer ran: refuse, write nothing
    res4 = tuning.fsrs_optimize_compute(col, plan3)
    tuning.update_deck_preset(col, preset_id=1, set_values={"fsrsParams": [0.4] * 21})
    snap = snapshot(col)
    assert code_of(lambda: tuning.fsrs_optimize_apply(col, plan3, res4, apply=True,
                                                      force=False)) == "validation_error"
    assert snapshot(col) == snap
    col.undo()

    # too little history: empty params -> insufficient_reviews (per preset)
    plan5 = tuning.fsrs_optimize_plan(col, preset_name="Cram")
    res5 = tuning.fsrs_optimize_compute(col, plan5)
    assert res5[0]["decision"] == "insufficient_reviews" and res5[0]["evaluation"] is None
    # all=true covers every preset, each with its own decision
    allplan = tuning.fsrs_optimize_plan(col, all_presets=True)
    decisions = {r["name"]: r["decision"] for r in tuning.fsrs_optimize_compute(col, allplan)}
    assert decisions["Default"] == "apply" and decisions["Cram"] == "insufficient_reviews", decisions


def test5b_threshold():
    """The minimum history for Anki's optimizer, found empirically (synthetic
    shape: ~3 trainable reviews per card). Recorded in SPEC 38.5."""
    found = {}
    for cards in (20, 70, 90, 300):
        c = new_col("thr%d" % cards)
        add_basic(c, "Default", cards)
        synth_reviews(c, c.db.list("select id from cards"), reviews_per_card=4)
        plan = tuning.fsrs_optimize_plan(c, preset_id=1)
        row = tuning.fsrs_optimize_compute(c, plan)[0]
        found[cards] = (row["reviewCount"], row["decision"])
        c.close()
    # not a fixed count: it depends on the history's shape (70 cards fit, 90
    # did not, in one measured run) — so only the ends are pinned
    assert found[20][1] == "insufficient_reviews", found
    assert found[300][1] == "apply", found
    print("      optimizer outcomes (cards: trainable reviews, decision):", found)


# ============================================================================
# 6 — fsrsSimulate (core halves)
# ============================================================================
def test6_simulate():
    for bad in (0.5, 1.0, [], [0.9] * 11, "0.9", True, [0.9, None]):
        assert code_of(lambda: tuning.fsrs_simulate_plan(col, preset_id=1,
                                                         desired_retention=bad)) == "invalid_param", bad
    for kw in ({"days": 0}, {"days": 4000}, {"new_cards_per_day": -1}, {"series": "monthly"},
               {"additional_new_cards": -5}):
        assert code_of(lambda: tuning.fsrs_simulate_plan(col, preset_id=1, desired_retention=0.9,
                                                         **kw)) == "invalid_param", kw
    plan = tuning.fsrs_simulate_plan(col, preset_name="Default", desired_retention=[0.8, 0.9, 0.95],
                                     days=120, series="weekly")
    assert plan["paramsSource"] == "fsrs_defaults" and plan["newCardsPerDay"] == 20
    # anki's simulator stores the memory states it computes in card data —
    # and NOTHING else (no undo entry, mod/usn/due/queue untouched): pinned
    snap = snapshot(col)
    usn = col.db.all("select id, usn, mod, due, queue, ivl from cards order by id")
    out = tuning.fsrs_simulate_run(col, plan)
    after = snapshot(col)
    assert after[:6] == snap[:6] and after[7] == snap[7], "the simulator wrote beyond card data"
    assert col.db.all("select id, usn, mod, due, queue, ivl from cards order by id") == usn
    changed = [a for a, b in zip(snap[6], after[6]) if a != b]
    assert changed and all(a[:9] == b[:9] for a, b in zip(snap[6], after[6])), "only data may change"
    assert '"s":' in col.db.scalar("select data from cards where id = ?", changed[0][0])
    snap2 = snapshot(col)
    tuning.fsrs_simulate_run(col, plan)
    assert snapshot(col) == snap2, "a repeat simulation with the same params rewrote cards"
    assert "_request" not in out and "retentions" not in out
    res = out["results"]
    assert [r["desiredRetention"] for r in res] == [0.8, 0.9, 0.95]
    totals = [r["totalReviews"] for r in res]
    assert totals[0] < totals[1] < totals[2], totals  # higher retention, more work
    for r in res:
        assert len(r["series"]["reviews"]) == math.ceil(120 / 7)
        assert sum(r["series"]["reviews"]) == r["totalReviews"]
        assert r["avgReviewsPerDay"] == round(r["totalReviews"] / 120, 1)
        assert r["peakReviewsPerDay"] >= r["avgReviewsPerDay"]
    daily = tuning.fsrs_simulate_run(col, tuning.fsrs_simulate_plan(
        col, preset_id=1, desired_retention=0.9, days=30, series="daily",
        additional_new_cards=50, new_cards_per_day=10))
    r = daily["results"][0]
    # additionalNewCards is ON TOP of the preset's own unsuspended new cards
    own_new = len(col.find_cards("preset:Default -is:suspended is:new"))
    assert len(r["series"]["reviews"]) == 30 and r["totalNewCards"] == 50 + own_new, \
        (r["totalNewCards"], own_new)
    plain = tuning.fsrs_simulate_run(col, tuning.fsrs_simulate_plan(col, preset_id=1,
                                                                    desired_retention=0.9, days=10))
    assert "series" not in plain["results"][0]


# ============================================================================
# 7 — noteTypeReport
# ============================================================================
ncol = new_col("notetypes")


def _clone_notetype(c, source, name, extra_field=None):
    m = c.models.copy(c.models.by_name(source), add=False)
    m["name"] = name
    if extra_field:
        c.models.add_field(m, c.models.new_field(extra_field))
    c.models.add_dict(m)
    return c.models.by_name(name)


def test7_notetype_report():
    _clone_notetype(ncol, "Basic", "Basic-1a2b3")
    _clone_notetype(ncol, "Basic", "AnKingish", extra_field=tuning.ANKIHUB_FIELD)
    add_basic(ncol, "D", 3, "x", model="Basic-1a2b3")
    r = tuning.note_type_report(ncol)
    rows = {t["name"]: t for t in r["noteTypes"]}
    assert rows["Basic-1a2b3"]["cloneOf"] == "Basic" and rows["Basic-1a2b3"]["noteCount"] == 3
    assert rows["Basic-1a2b3"]["cardCount"] == 3 and rows["Basic-1a2b3"]["unused"] is False
    assert rows["AnKingish"]["ankihubManaged"] is True and rows["AnKingish"]["unused"] is True
    assert rows["Cloze"]["kind"] == "cloze" and rows["Basic"]["sortField"] == "Front"
    assert r["clones"] == 1 and r["total"] == len(rows) and r["truncated"] is False
    page = tuning.note_type_report(ncol, limit=2, offset=1)
    assert len(page["noteTypes"]) == 2 and page["truncated"] is True and page["total"] == r["total"]
    assert code_of(lambda: tuning.note_type_report(ncol, limit=0)) == "invalid_param"


# ============================================================================
# 8 — changeNoteType
# ============================================================================
def _cloze_note(c, text):
    n = c.new_note(c.models.by_name("Cloze"))
    n["Text"] = text
    n["Back Extra"] = "extra"
    c.add_note(n, c.decks.id("D"))
    return n.id


def test8_change_refusals_and_dry_run():
    c = ncol
    rev = add_basic(c, "D", 4, "r", model="Basic (and reversed card)")
    cz = _cloze_note(c, "{{c1::a}} {{c2::b}} {{c3::c}}")
    synth_reviews(c, c.db.list("select id from cards where nid = ?", rev[0]))
    # mixed source note types: refused (the backend itself would silently
    # convert the stray note — probe-verified)
    assert code_of(lambda: tuning.change_note_type(c, [rev[0], cz], "Basic", dry_run=True)) \
        == "validation_error"
    assert code_of(lambda: tuning.change_note_type(c, [rev[0], 42], "Basic", dry_run=True)) \
        == "not_found"
    assert code_of(lambda: tuning.change_note_type(c, [rev[0]], "Nope", dry_run=True)) == "not_found"
    assert code_of(lambda: tuning.change_note_type(c, [], "Basic", dry_run=True)) == "invalid_param"
    # AnkiHub-managed note types, source or target
    assert code_of(lambda: tuning.change_note_type(c, [rev[0]], "AnKingish", dry_run=True)) \
        == "validation_error"
    ok = tuning.change_note_type(c, [rev[0]], "AnKingish", dry_run=True, allow_ankihub_notes=True)
    assert ok["undoEntry"] is None
    # map validation
    fm = {"Front": "Front", "Back": None}
    for bad in ({"Front": "Front"}, {"Front": "Front", "Back": None, "Zzz": None},
                {"Front": "Nope", "Back": None}, {"Front": "Front", "Back": "Front"}, ["Front"]):
        assert code_of(lambda: tuning.change_note_type(c, [rev[0]], "Basic", field_map=bad,
                                                       template_map={"Card 1": "Card 1", "Card 2": None},
                                                       dry_run=True)) == "invalid_param", bad
    assert code_of(lambda: tuning.change_note_type(c, [cz], "Basic (and reversed card)",
                                                   field_map={"Text": "Front", "Back Extra": "Back"},
                                                   template_map={"Cloze": "Card 1"},
                                                   dry_run=True)) == "invalid_param"
    # real runs never guess a mapping
    assert code_of(lambda: tuning.change_note_type(c, [rev[0]], "Basic", accept_full_sync=True)) \
        == "invalid_param"
    assert code_of(lambda: tuning.change_note_type(c, [rev[0]], "Basic", field_map=fm,
                                                   accept_full_sync=True)) == "invalid_param"

    # dry run: suggestions, warnings, provably zero writes
    snap = snapshot(c)
    dry = tuning.change_note_type(c, rev[:2], "Basic", dry_run=True)
    assert snapshot(c) == snap, "dry run wrote something"
    assert dry["fieldMapSource"] == "anki_suggestion" and dry["fieldMap"] == {"Front": "Front", "Back": "Back"}
    assert dry["templateMap"] == {"Card 1": "Card 1", "Card 2": None}
    assert dry["cardsToDelete"] == 2 and dry["reviewCardsToDelete"] == 1, dry
    assert dry["revlogRowsOfDeletedCards"] == c.db.scalar(
        "select count() from revlog where cid = (select id from cards where nid = ? and ord = 1)", rev[0])
    assert any(w.startswith("DATA LOSS") and "card(s)" in w for w in dry["warnings"])
    assert dry["fullSyncRequired"] is True
    fdry = tuning.change_note_type(c, rev[:2], "Basic", field_map=fm,
                                   template_map={"Card 1": "Card 1", "Card 2": None}, dry_run=True)
    assert fdry["fieldsDropped"] == [{"field": "Back", "notesWithContent": 2}]
    assert any("field 'Back'" in w for w in fdry["warnings"]) and fdry["newFieldsLeftEmpty"] == ["Back"]

    # the full-sync guard: refused, nothing written, message says why
    msg = message_of(lambda: tuning.change_note_type(
        c, rev[:2], "Basic", field_map=fm, template_map={"Card 1": "Card 1", "Card 2": None}))
    assert msg.startswith("[validation_error]") and "FULL sync" in msg and "acceptFullSync" in msg
    assert snapshot(c) == snap


def test8b_change_real_undo_and_sync_mark():
    c = ncol
    rev = c.db.list("select id from notes where mid = ? order by id",
                    c.models.by_name("Basic (and reversed card)")["id"])
    # emulate a collection that is in sync: last sync == schema mtime
    c.db.execute("update col set ls = scm")
    assert not c.schema_changed()
    snap = snapshot(c)
    doomed = c.db.list("select id from cards where nid in (?, ?) and ord = 1", rev[0], rev[1])
    revlog_before = c.db.scalar("select count() from revlog")
    fm = {"Front": "Front", "Back": None}
    dry = tuning.change_note_type(c, rev[:2], "Basic", field_map=fm,
                                  template_map={"Card 1": "Card 1", "Card 2": None}, dry_run=True)
    assert dry["fullSyncAlreadyPending"] is False
    real = tuning.change_note_type(c, rev[:2], "Basic", field_map=fm,
                                   template_map={"Card 1": "Card 1", "Card 2": None},
                                   accept_full_sync=True, undo_label="to basic")
    assert real["changed"] == 2 and real["cardsDeleted"] == dry["cardsToDelete"] == 2
    assert real["undoEntry"] == "Agent Connect: to basic" == c.undo_status().undo
    assert c.schema_changed(), "a note-type change must mark the schema (full sync)"
    assert c.db.list("select id from cards where id in (?, ?)", *doomed) == []
    assert c.db.scalar("select count() from revlog") == revlog_before, \
        "revlog rows of deleted cards are kept (documented)"
    assert all(c.get_note(n)["Back"] == "" for n in rev[:2])
    # ONE undo restores notes, cards and the schema mark
    c.undo()
    after = snapshot(c)
    assert after[5] == snap[5] and after[6] == snap[6], "undo did not restore notes/cards"
    assert after[2] == snap[2] and not c.schema_changed(), "undo did not clear the full-sync mark"


def test8c_change_cloze_parity():
    c = ncol
    cz = _cloze_note(c, "{{c1::x}} {{c2::y}} {{c3::z}}")
    # cloze -> standard (2 templates): cards c3+ are deleted (probe-verified rule)
    fm = {"Text": "Front", "Back Extra": "Back"}
    dry = tuning.change_note_type(c, [cz], "Basic (and reversed card)", field_map=fm, dry_run=True)
    assert dry["templateMap"] is None and dry["cardsToDelete"] == 1, dry
    real = tuning.change_note_type(c, [cz], "Basic (and reversed card)", field_map=fm,
                                   accept_full_sync=True)
    assert real["cardsDeleted"] == 1 and sorted(c.db.list("select ord from cards where nid = ?", cz)) == [0, 1]
    c.undo()
    # standard -> cloze keeps every card (empty-card warning instead)
    rv = add_basic(c, "D", 1, "rc", model="Basic (and reversed card)")[0]
    d2 = tuning.change_note_type(c, [rv], "Cloze", field_map={"Front": "Text", "Back": "Back Extra"},
                                 dry_run=True)
    assert d2["cardsToDelete"] == 0 and any("empty card" in w for w in d2["warnings"])
    r2 = tuning.change_note_type(c, [rv], "Cloze", field_map={"Front": "Text", "Back": "Back Extra"},
                                 accept_full_sync=True)
    assert r2["cardsDeleted"] == 0 and c.db.scalar("select count() from cards where nid = ?", rv) == 2
    c.undo()


# ============================================================================
# 9 — plus.py: job wrappers (fake taskman), lockstep (loads aqt: keep LAST)
# ============================================================================
EXPECT_PARAMS = {
    "deckPresetReport": "includeParams=false",
    "updateDeckPreset": "presetId=null, presetName=null, set=null, dryRun=false, undoLabel=null",
    "assignDeckPreset": "deckNames=null, deckIds=null, presetId=null, presetName=null, "
                        "includeSubdecks=false, dryRun=false, undoLabel=null",
    "createDeckPreset": "name, cloneFrom=null, dryRun=false, undoLabel=null",
    "fsrsOptimize": "presetId=null, presetName=null, all=false, apply=false, force=false, "
                    "dryRun=false, undoLabel=null",
    "fsrsSimulate": "presetId=null, presetName=null, desiredRetention=null, days=365, "
                    "newCardsPerDay=null, reviewsPerDay=null, additionalNewCards=0, series=\"none\"",
    "fsrsJobStatus": "jobId=null",
    "noteTypeReport": "limit=200, offset=0",
    "changeNoteType": "noteIds, newNoteType, fieldMap=null, templateMap=null, dryRun=false, "
                      "acceptFullSync=false, allowAnkiHubNotes=false, undoLabel=null",
}
NEW = list(EXPECT_PARAMS)


class FakeTaskman:
    def __init__(self):
        self.defer = False
        self.pending = []
        self.kwargs = []

    def run_in_background(self, task, on_done, **kwargs):
        self.kwargs.append(kwargs)
        self.pending.append((task, on_done))
        if not self.defer:
            self.flush()

    def flush(self):
        while self.pending:
            task, on_done = self.pending.pop(0)
            fut = concurrent.futures.Future()
            try:
                fut.set_result(task())
            except Exception as e:
                fut.set_exception(e)
            on_done(fut)


def test9_jobs_and_lockstep():
    plus = importlib.import_module(PKG + ".plus")

    class MW:
        taskman = FakeTaskman()

    class Bridge(plus.PlusMixin):
        def __init__(self, c):
            self._c = c
            self._mw = MW()

        def collection(self):
            return self._c

        def window(self):
            return self._mw

    b = Bridge(col)
    tm = b._mw.taskman
    assert code_of(b.fsrsJobStatus) == "not_found"
    # dryRun: synchronous plan, no job started
    dry = b.fsrsOptimize(presetName="Default", dryRun=True)
    assert dry["dryRun"] is True and dry["wouldOptimize"][0]["name"] == "Default" and not tm.kwargs
    assert code_of(lambda: b.fsrsOptimize(presetName="Default", force=True)) == "invalid_param"
    assert code_of(lambda: b.fsrsOptimize(presetName="Default", apply="yes")) == "invalid_param"
    # deferred job: one at a time
    tm.defer = True
    sub = b.fsrsOptimize(presetName="Default")
    assert sub["started"] is True and tm.kwargs[-1] == {"uses_collection": True}
    st = b.fsrsJobStatus(jobId=sub["jobId"])
    assert st["state"] == "running" and st["kind"] == "fsrsOptimize"
    assert b.fsrsSimulate(presetName="Default") == {"started": False, "reason": "job_running",
                                                    "jobId": sub["jobId"]}
    tm.defer = False
    tm.flush()
    st = b.fsrsJobStatus()
    assert st["state"] == "done" and st["finishedMs"] >= st["startedMs"], st
    assert st["result"]["applied"] == [] and st["result"]["presets"][0]["decision"] == "apply"
    # apply through the job: one undo entry, written on the on_done side
    applied = b.fsrsJobStatus(jobId=b.fsrsOptimize(presetId=1, apply=True)["jobId"])
    assert applied["state"] == "done" and applied["result"]["undoEntry"] == tuning.UNDO_FSRS_OPTIMIZE
    col.undo()
    # insufficient history on ONE preset: the job ends in error with the code,
    # and keeps the per-preset result
    bad = b.fsrsJobStatus(jobId=b.fsrsOptimize(presetName="Cram", apply=True)["jobId"])
    assert bad["state"] == "error" and bad["error"]["code"] == "insufficient_reviews", bad
    assert bad["result"]["presets"][0]["reviewCount"] == 0
    # a sync that started meanwhile blocks the apply
    tm.defer = True
    sub = b.fsrsOptimize(presetId=1, apply=True)
    b._plusSyncJobState = {"state": "syncing", "startedMs": int(time.time() * 1000)}
    tm.flush()
    b._plusSyncJobState = {"state": "idle", "startedMs": None}
    tm.defer = False
    st = b.fsrsJobStatus(jobId=sub["jobId"])
    assert st["state"] == "error" and st["error"]["code"] == "sync_in_progress", st
    assert list(preset("Default").config.fsrs_params_6) == []
    # simulate job (default retention = the preset's own)
    sim = b.fsrsJobStatus(jobId=b.fsrsSimulate(presetName="Default", days=30)["jobId"])
    assert sim["state"] == "done" and sim["result"]["results"][0]["desiredRetention"] == 0.9
    assert code_of(lambda: b.fsrsJobStatus(jobId="nope")) == "not_found"
    assert code_of(lambda: b.fsrsJobStatus(jobId=5)) == "invalid_param"
    # wrappers reach the core
    assert b.deckPresetReport()["total"] >= 2
    assert code_of(lambda: b.createDeckPreset("X", cloneFrom=True)) == "invalid_param"
    assert b.createDeckPreset("X", cloneFrom="Cram", dryRun=True)["clonedFrom"] == "Cram"
    assert b.noteTypeReport(limit=1)["truncated"] is True

    # ---- lockstep
    for name in NEW:
        assert name in core.PLUS_ACTIONS, name
        assert core.PLUS_ACTION_SUMMARIES[name].strip() and core.PLUS_ACTION_RETURNS[name].strip()
    assert core.PLUS_ACTIONS[-1] == "plusInfo"
    block = core.PLUS_ACTIONS[core.PLUS_ACTIONS.index(NEW[0]):-1]
    assert block[:len(NEW)] == ["deckPresetReport", "updateDeckPreset", "assignDeckPreset",
                                "createDeckPreset", "fsrsOptimize", "fsrsSimulate",
                                "fsrsJobStatus", "noteTypeReport", "changeNoteType"]
    for name in ("updateDeckPreset", "assignDeckPreset", "createDeckPreset", "fsrsOptimize",
                 "fsrsSimulate", "changeNoteType"):
        assert core.PLUS_ACTION_PRESERVES[name].strip(), name
    for name in ("deckPresetReport", "fsrsJobStatus", "noteTypeReport"):
        assert name not in core.PLUS_ACTION_PRESERVES, name
    assert len(core.PLUS_ACTIONS) == EXPECTED.ACTIONS
    assert "tune workload" in [r["name"] for r in core.PLUS_RECIPES]
    util_mod = sys.modules[PKG + ".util"]
    orig = util_mod.setting
    util_mod.setting = lambda key: util_mod.DEFAULT_CONFIG[key]
    try:
        info = plus.PlusMixin().plusInfo()
    finally:
        util_mod.setting = orig
    for name, params in EXPECT_PARAMS.items():
        assert info["actionDocs"][name]["params"] == params, (name, info["actionDocs"][name]["params"])
    with open(os.path.join(REPO, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    with open(os.path.join(REPO, "SPEC.md"), encoding="utf-8") as fh:
        spec = fh.read()
    with open(os.path.join(REPO, "skills", "anki-bulk-cards", "SKILL.md"), encoding="utf-8") as fh:
        skill = fh.read()
    for name in NEW:
        assert "| `%s` |" % name in readme, name
        assert "`%s`" % name in spec.split("## 38. Tuning and restructuring", 1)[1], name
    assert ("**%d new actions**" % EXPECTED.ACTIONS) in readme
    assert "## 38. Tuning and restructuring" in spec
    assert "changeNoteType" in skill and "full sync" in skill


run("1  deckPresetReport", test1_report)
run("2  updateDeckPreset", test2_update)
run("3  createDeckPreset", test3_create)
run("4  assignDeckPreset", test4_assign)
run("5  fsrsOptimize core", test5_optimize)
run("5b optimizer threshold", test5b_threshold)
run("6  fsrsSimulate core", test6_simulate)
run("7  noteTypeReport", test7_notetype_report)
run("8  changeNoteType refusals + dry run", test8_change_refusals_and_dry_run)
run("8b changeNoteType real run, undo, sync mark", test8b_change_real_undo_and_sync_mark)
run("8c changeNoteType cloze parity", test8c_change_cloze_parity)
run("9  jobs + lockstep (loads aqt)", test9_jobs_and_lockstep)

col.close()
ncol.close()
failed = [name for name, ok, _ in RESULTS if not ok]
print("%d/%d passed" % (len(RESULTS) - len(failed), len(RESULTS)))
if failed:
    print("FAILED: " + ", ".join(failed))
    sys.exit(1)
