"""Regression tests for the revision-24 review findings (2026-11-15):
media still in use must never count as unused, subdeck assignment keeps each
subdeck's own limits, Check Database needs a fresh backup and a full-sync
opt-in, and preset input validation never crashes.

Run with: <anki-python> tests/headless_review24_test.py   (see tests/run_all.py)
"""
import importlib
import os
import shutil
import sys
import tempfile
import traceback
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = "ancp_review24_pkg"
pkg = types.ModuleType(PKG)
pkg.__path__ = [os.path.join(REPO, "connect_plus")]
pkg.__package__ = PKG
sys.modules[PKG] = pkg
sys.dont_write_bytecode = True
tuning = importlib.import_module(PKG + ".tuning")
mech = importlib.import_module(PKG + ".mechanic")
core = sys.modules[PKG + ".core"]
dt = importlib.import_module(PKG + ".devtools")

import anki.lang  # noqa: E402
from anki.collection import Collection  # noqa: E402

anki.lang.set_lang("en_US")
SCRATCH = tempfile.mkdtemp(prefix="ancp_review24_",
                           dir=os.environ.get("ANCP_TEST_SCRATCH") or None)
RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append(True)
        print("PASS  " + name)
    except Exception:
        RESULTS.append(False)
        print("FAIL  " + name)
        traceback.print_exc()


def new_col(tag):
    folder = os.path.join(SCRATCH, tag)
    os.makedirs(folder)
    return Collection(os.path.join(folder, "collection.anki2"))


def add_basic(col, front, back=""):
    note = col.new_note(col.models.by_name("Basic"))
    note["Front"], note["Back"] = front, back
    col.add_note(note, col.decks.id("Default"))
    return note


def test1_media_in_use_is_never_unused():
    col = new_col("media")
    media = col.media.dir()
    files = ["a&b.png", "sn&2.mp3", "Case.PNG", "vid.mp4", "nl.png", "lazy.png",
             "e.png", "q.png", "tpl.png", "back.png", "f2.woff", "my pic (1).jpg",
             "café.png", "truly-unused.png"]
    for name in files:
        with open(os.path.join(media, name), "wb") as fh:
            fh.write(b"x")
    fields = ['<img src="a&amp;b.png">', "[sound:sn&amp;2.mp3]", '<img src="case.png">',
              '<video src="vid.mp4"></video>', '<img\nsrc="nl.png">',
              '<img data-src="lazy.png">', 'src="e.png&quot;"', '<img alt="a>b" src="q.png">',
              '<img src="my%20pic%20(1).jpg">', '<img src="café.png">']
    for value in fields:
        add_basic(col, value)
    basic = col.models.by_name("Basic")
    basic["tmpls"][0]["afmt"] += '<img src="tpl.png">'
    basic["css"] += ".card { background: url(back.png); } @font-face { src: url('f2.woff'); }"
    col.models.update_dict(basic)
    unused = core._unused_media_names(col, set(os.listdir(media)))
    assert unused == ["truly-unused.png"], unused
    # the trash refuses an in-use name passed explicitly; dry run lists only
    # the truly unused file
    dry = mech.trash_unused_media(col, dry_run=True)
    names = [row["name"] if isinstance(row, dict) else row for row in dry["wouldTrash"]]
    assert names == ["truly-unused.png"] and dry["count"] == 1, dry
    try:
        mech.trash_unused_media(col, names=["vid.mp4"])
        raise AssertionError("trashed a file still in use")
    except core.PlusError as err:
        assert "still in use" in str(err), str(err)
    assert os.path.exists(os.path.join(media, "vid.mp4"))
    col.close()


def test2_subdecks_keep_their_own_limits():
    col = new_col("subdecks")
    parent = col.decks.id("Par")
    kid_id = col.decks.id("Par::Kid")
    kid = col.decks.get(kid_id)
    kid["newLimit"], kid["reviewLimit"] = 7, 33
    kid["newLimitToday"] = {"limit": 3, "today": col.sched.today}
    col.decks.save(kid)
    preset = col.decks.add_config("B")
    out = tuning.assign_deck_preset(col, deck_names=["Par"], preset_name="B",
                                    include_subdecks=True)
    assert out["allLanded"] is True, out
    assert {c["deck"] for c in out["assigned"]} == {"Par", "Par::Kid"}, out
    kid = col.decks.get(kid_id)
    assert kid["conf"] == preset["id"] and col.decks.get(parent)["conf"] == preset["id"]
    assert kid.get("newLimit") == 7 and kid.get("reviewLimit") == 33, kid
    assert (kid.get("newLimitToday") or {}).get("limit") == 3, kid
    # still one undo entry for the whole assignment
    assert col.undo_status().undo == out["undoEntry"], col.undo_status()
    col.close()


def test3_check_database_needs_a_fresh_backup():
    col = new_col("checkdb")
    add_basic(col, "front")
    real = core.create_backup
    core.create_backup = lambda c, force=False: {"created": False}
    try:
        try:
            mech.check_database(col)
            raise AssertionError("ran Check Database without a fresh backup")
        except core.PlusError as err:
            assert "fresh backup" in str(err), str(err)
    finally:
        core.create_backup = real
    result = mech.check_database(col)
    assert result["ok"] is True and os.path.isfile(result["backupPath"]), result
    col.close()


def test4_validation_never_crashes():
    col = new_col("validate")
    for bad in ({"newPerDay": 10 ** 400}, {"desiredRetention": 10 ** 400},
                {"fsrsParams": [1.0] * (tuning.FSRS_PARAM_COUNT - 1) + [10 ** 400]},
                {"fsrsParams": [1.0] * (tuning.FSRS_PARAM_COUNT - 1) + [500.0]},
                {"fsrsParams": [1.0] * (tuning.FSRS_PARAM_COUNT - 1) + [-1.0]}):
        try:
            tuning.update_deck_preset(col, preset_name="Default", set_values=bad,
                                      dry_run=True)
            raise AssertionError("accepted %r" % (bad,))
        except core.PlusError as err:
            assert str(err).startswith("[invalid_param] "), str(err)
    enum_keys = [k for k, (_f, kind, _a) in tuning.PRESET_KEYS.items() if kind == "enum"]
    assert enum_keys, "no enum preset keys to probe"
    try:
        tuning.update_deck_preset(col, preset_name="Default",
                                  set_values={enum_keys[0]: ["x"]}, dry_run=True)
        raise AssertionError("accepted a list as an enum value")
    except core.PlusError as err:
        assert str(err).startswith("[invalid_param] "), str(err)
    col.close()


def test5_agent_log_covers_doctor_and_tuning_writes():
    for action in ("checkDatabase", "checkMedia", "trashUnusedMedia", "restoreTrashedMedia",
                   "updateDeckPreset", "assignDeckPreset", "createDeckPreset",
                   "changeNoteType", "fsrsSimulate"):
        assert dt.should_log(action, {}), action
        assert not dt.should_log(action, {"dryRun": True}), action
    assert not dt.should_log("findDuplicateNotes", {"fieldName": "Front"})
    assert dt.should_log("findDuplicateNotes", {"fieldName": "Front", "tagDuplicates": True})
    assert not dt.should_log("fsrsOptimize", {"presetName": "Default"})
    assert dt.should_log("fsrsOptimize", {"presetName": "Default", "apply": True})
    for action in ("collectionOverview", "collectionDoctor", "leechReport",
                   "workloadForecast", "deckPresetReport", "noteTypeReport", "fsrsJobStatus"):
        assert not dt.should_log(action, {}), action


def test6_review2_hardening():
    import subprocess
    import time
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import anki_sandbox as sb_mod
    # addonConfig reads mask secret-looking values unless devTools is on
    config = {"apiKey": "sk-123", "nested": {"authToken": "t", "port": 8766},
              "list": [{"password": "p"}], "hotkeyEnabled": True, "apiKeyEmpty": "",
              "deck": "Default"}
    out, masked = dt.redact_secrets(config)
    assert out["apiKey"] == dt.REDACTED and out["nested"]["authToken"] == dt.REDACTED
    assert out["list"][0]["password"] == dt.REDACTED
    assert out["nested"]["port"] == 8766 and out["deck"] == "Default"
    assert out["hotkeyEnabled"] is True and out["apiKeyEmpty"] == ""
    assert sorted(masked) == ["apiKey", "list[0].password", "nested.authToken"], masked
    assert config["apiKey"] == "sk-123"  # the original is untouched
    # the real-Anki-folder refusal is case-insensitive (macOS volumes are)
    real = sb_mod.REAL_ANKI_BASE
    assert sb_mod.inside(os.path.join(real.lower(), "x", "base"), real)
    assert sb_mod.inside(os.path.join(real.upper(), "x"), real)
    assert not sb_mod.inside(os.path.join(SCRATCH, "x"), real)
    # owns(): only a process whose command ends with "-I <launch.py>"
    home = os.path.join(SCRATCH, "sbhome")
    os.makedirs(os.path.join(home, "own"))
    sandbox = sb_mod.Sandbox("own", home=home)
    with open(sandbox.launch_path, "w") as fh:
        fh.write("import time\ntime.sleep(30)\n")
    impostor = subprocess.Popen(["/bin/sh", "-c", "sleep 30", "x", sandbox.launch_path])
    real_proc = subprocess.Popen([sys.executable, "-I", sandbox.launch_path])
    try:
        time.sleep(0.5)
        assert not sandbox.owns(impostor.pid), "adopted a process that only mentions launch.py"
        assert sandbox.owns(real_proc.pid), "did not recognize its own launch.py process"
    finally:
        impostor.kill()
        real_proc.kill()
        impostor.wait()
        real_proc.wait()


run("1 media in use (escaped, case, video, template, CSS, NFD, %20) is never unused",
    test1_media_in_use_is_never_unused)
run("2 includeSubdecks keeps each subdeck's own limits, one undo entry",
    test2_subdecks_keep_their_own_limits)
run("3 checkDatabase refuses without a fresh backup", test3_check_database_needs_a_fresh_backup)
run("4 preset validation: huge ints, out-of-range params, list enums -> coded errors",
    test4_validation_never_crashes)

run("5 agentLog records the doctor and tuning writes, not their reads",
    test5_agent_log_covers_doctor_and_tuning_writes)

run("6 secrets masked in config reads, case-insensitive folder guard, strict pid ownership",
    test6_review2_hardening)

shutil.rmtree(SCRATCH, ignore_errors=True)
passed = sum(RESULTS)
print("\n===== SUMMARY =====\n%d/%d passed" % (passed, len(RESULTS)))
sys.exit(0 if passed == len(RESULTS) else 1)
