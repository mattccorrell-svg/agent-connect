# Headless verification for SPEC 36 (revision 24): the add-on test bench.
#
# Run with: <anki-venv>/bin/python headless_testbench_test.py
#
# NO ANKI IS LAUNCHED. Pure logic plus a tiny offscreen QApplication for the
# grab/window/menu helpers:
#   1. registration + doc/config lockstep
#   2. traceback attribution + the error ring (hook chaining)
#   3. addonConfig change validation and diff
#   4. agentLog: should_log, privacy, rotation, read, lockstep with preserves
#   5. gating: every gated wrapper refuses first while devTools is off
#   6. label / menu / button matching, JS wrapper and result decoding
#   7. Qt helpers offscreen: grab with overlays, window matching, menu walk
#   8. sandbox tool: path/port/name refusals, launch.py + env, copy, package
#      build and install, never a real launch
#   9. web.py advanceClients keeps clients accepted in a nested loop

import importlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
import types
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _suite_expected as EXPECTED  # noqa: E402

PKG = "ancp_testbench_pkg"
SCRATCH = (os.environ.get("ANCP_TEST_SCRATCH")
           or tempfile.mkdtemp(prefix="ancp_test_testbench_"))
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), "scratch must not be under ~/Library"
assert "Anki2" not in SCRATCH
if os.path.exists(SCRATCH):
    shutil.rmtree(SCRATCH)
os.makedirs(SCRATCH)
sys.dont_write_bytecode = True
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def load_plus():
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [os.path.join(REPO, "connect_plus")]
        pkg.__package__ = PKG
        sys.modules[PKG] = pkg
    return importlib.import_module(PKG + ".plus")


plus = load_plus()
core = sys.modules[PKG + ".core"]
util_mod = sys.modules[PKG + ".util"]
dt = sys.modules[PKG + ".devtools"]
web = importlib.import_module(PKG + ".web")

spec = importlib.util.spec_from_file_location("anki_sandbox", os.path.join(REPO, "tools", "anki_sandbox.py"))
sbx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sbx)

NEW = ["guiScreenshot", "guiWindows", "guiWebEval", "guiMenuAction", "guiDialogAction",
       "addonList", "addonErrors", "addonConfig", "addonSetEnabled", "agentLog"]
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
    except Exception as e:
        assert str(e).startswith("[%s] " % code), str(e)
        return str(e)
    raise AssertionError("expected [%s]" % code)


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as fh:
        return fh.read()


class Bridge(plus.PlusMixin):
    pass


def with_settings(values, fn):
    orig = util_mod.setting
    util_mod.setting = lambda key: values[key] if key in values else util_mod.DEFAULT_CONFIG[key]
    try:
        return fn()
    finally:
        util_mod.setting = orig


# ============================================================================
# 1 — registration + lockstep
# ============================================================================
def test1_registration():
    actions = core.PLUS_ACTIONS
    assert len(actions) == EXPECTED.ACTIONS == len(set(actions))
    assert actions[-1] == "plusInfo"
    # one contiguous block (rev 24 merged three tracks; plusInfo stays last)
    at = actions.index(NEW[0])
    assert actions[at:at + len(NEW)] == NEW and actions[-1] == "plusInfo", actions
    for table in (core.PLUS_ACTION_SUMMARIES, core.PLUS_ACTION_RETURNS, core.PLUS_ACTION_PRESERVES):
        for name in NEW:
            assert isinstance(table.get(name), str) and table[name].strip(), name
    for name in NEW:
        assert core.PLUS_ACTION_RETURNS[name].startswith("{"), name
    for name in ("guiWindows", "addonList", "agentLog"):
        assert "Read-only" in core.PLUS_ACTION_PRESERVES[name], name
    for name in dt.GATED_ACTIONS:
        assert "devTools" in core.PLUS_ACTION_SUMMARIES[name] or name == "addonConfig", name
    assert core.PLUS_ERROR_CODES["dev_tools_disabled"] is False
    assert core.PLUS_ERROR_CODES["timeout"] is True
    for code in ("dev_tools_disabled", "timeout"):
        assert core.PLUS_ERROR_CODE_DOCS[code]["reachable"] is True
    recipes = {r["name"]: r for r in core.PLUS_RECIPES}
    assert recipes["add-on test bench"]["example"]["action"] in actions
    assert "%d Agent Connect actions" % EXPECTED.ACTIONS in core.PLUS_ERROR_PREFIX_NOTE

    info = with_settings({}, lambda: Bridge().plusInfo())
    docs = info["actionDocs"]
    assert docs["guiScreenshot"]["params"] == ('target="main", title=null, path=null, maxWidth=null, '
                                               'returnBase64=false, overlays=true'), docs["guiScreenshot"]["params"]
    assert docs["guiWebEval"]["params"] == 'js, target="reviewer", timeoutMs=5000'
    assert docs["addonConfig"]["params"] == "folder, set=null, dryRun=false, allowNewKeys=false"
    assert docs["agentLog"]["params"] == "limit=50, sinceMs=null"
    eff = info["effectiveConfig"]
    assert eff["devTools"] == {"value": False, "source": "shipped_default"}, eff
    assert eff["agentLog"] == {"value": True, "source": "shipped_default"}, eff
    assert "devTools" in core.PLUS_ACTION_RETURNS["plusInfo"]

    shipped = json.loads(read("connect_plus", "config.json"))
    assert shipped["devTools"] is False is util_mod.DEFAULT_CONFIG["devTools"] is dt.DEFAULT_DEVTOOLS
    assert shipped["agentLog"] is True is util_mod.DEFAULT_CONFIG["agentLog"] is dt.DEFAULT_AGENT_LOG
    config_md = read("connect_plus", "config.md")
    readme, listing, spec_text = read("README.md"), read("LISTING.md"), read("SPEC.md")
    for token in ("devTools", "agentLog", "apiKey"):
        assert token in config_md, token
    assert "devTools" in listing and "apiKey" in listing
    for name in NEW:
        assert "`%s`" % name in readme, name
        assert "`%s`" % name in spec_text, name
    assert "**%d new actions**" % EXPECTED.ACTIONS in readme
    assert "## 36. Add-on test bench" in spec_text
    assert "the %d Agent Connect actions" % EXPECTED.ACTIONS in read("skills", "anki-bulk-cards", "SKILL.md")
    skill = read("skills", "anki-addon-testbench", "SKILL.md")
    for token in ("anki_sandbox.py", "8766", "offline", "reload", "addonErrors", "guiScreenshot"):
        assert token in skill, token
    # the audit hook and error capture are wired into the upstream entry points
    init = read("connect_plus", "__init__.py")
    assert "self._plusAgentLogRecord(name, params, api_return_value)" in init
    assert init.count("_plusAgentLogRecord") == 1, "the audit hook must be wired exactly once"
    assert "plus.start_error_capture()" in init


# ============================================================================
# 2 — attribution + error ring
# ============================================================================
TB = ('Traceback (most recent call last):\n'
      '  File "/A/Anki2/addons21/connect_plus/plus.py", line 3, in f\n'
      '  File "/A/Anki2/addons21/swole_mate/__init__.py", line 9, in g\n'
      '  File "/Applications/Anki.app/aqt/hooks_gen.py", line 1, in h\n'
      'RuntimeError: x\n')


def test2_attribution_and_ring():
    assert dt.attribute_addon(TB) == "swole_mate"
    assert dt.attribute_addon('  File "C:\\x\\addons21\\1234\\a.py"\n') == "1234"
    assert dt.attribute_addon('  File "/Applications/Anki.app/aqt/main.py"\n') is None
    dev = TB + '  File "/Users/me/repo/my_addon/__init__.py", line 2, in k\n'
    assert dt.attribute_addon(dev, {"/Users/me/repo/my_addon": "my_addon"}) == "my_addon"
    assert dt.attribute_addon(TB, {"/Users/me/repo/my_addon": "my_addon"}) == "swole_mate"

    cap = dt.ErrorCapture(size=3)
    seen = []
    orig_hook, orig_thread = sys.excepthook, threading.excepthook
    sys.excepthook = lambda *a: seen.append(a[0])
    threading.excepthook = lambda args: seen.append(("thread", args.exc_type))
    try:
        cap.install()
        cap.install()  # idempotent
        assert cap.hooked()
        for i in range(5):
            try:
                raise ValueError("boom %d" % i)
            except ValueError:
                sys.excepthook(*sys.exc_info())
        assert seen == [ValueError] * 5, "the previous hook must always run"
        rows, total = cap.read(limit=10)
        assert total == 3 and [r["message"] for r in rows] == ["boom 4", "boom 3", "boom 2"], rows
        assert set(rows[0]) == {"ts", "addon", "type", "message", "traceback", "source"}
        assert rows[0]["type"] == "ValueError" and rows[0]["addon"] is None
        t = threading.Thread(target=lambda: 1 / 0)
        t.start()
        t.join()
        assert seen[-1] == ("thread", ZeroDivisionError)
        rows, _ = cap.read(limit=1)
        assert rows[0]["source"] == "thread" and rows[0]["type"] == "ZeroDivisionError"
        since = rows[0]["ts"] + 1
        assert cap.read(since_ms=since)[1] == 0
        rows, total = cap.read(limit=1, clear=True)
        assert total == 3 and len(rows) == 1 and cap.read()[1] == 0
        cap.record(None, None, None)  # garbage in: never raises
        sys.excepthook = lambda *a: None  # another add-on replaced it
        assert not cap.hooked()
    finally:
        sys.excepthook, threading.excepthook = orig_hook, orig_thread
    big = dt.ErrorCapture()
    try:
        raise RuntimeError("m" * 2000)
    except RuntimeError:
        big.record(*sys.exc_info())
    row = big.read()[0][0]
    assert len(row["message"]) <= dt.ERROR_MESSAGE_CAP + 1 and len(row["traceback"]) <= dt.ERROR_TRACEBACK_CAP + 1


# ============================================================================
# 3 — addonConfig change validation
# ============================================================================
def test3_config_change():
    shipped = {"a": 1, "b": [1, 2], "c": "x"}
    stored = {"a": 5}
    new_stored, after, diff = dt.config_change("f", shipped, stored, {"b": [1, 2], "c": "y"})
    assert new_stored == {"a": 5, "c": "y"}, new_stored          # shipped defaults not copied in
    assert after == {"a": 5, "b": [1, 2], "c": "y"}
    assert diff == [{"key": "c", "before": "x", "after": "y", "new": False}]
    _, _, diff = dt.config_change("f", shipped, stored, {"a": 5})
    assert diff == []
    msg = raises("invalid_param", dt.config_change, "f", shipped, stored, {"zz": 1})
    assert "zz" in msg and "allowNewKeys" in msg
    new_stored, after, diff = dt.config_change("f", shipped, None, {"zz": 1}, allow_new_keys=True)
    assert new_stored == {"zz": 1} and diff[0]["new"] is True and after["zz"] == 1
    raises("validation_error", dt.config_change, "f", None, {}, {"a": 1})
    raises("invalid_param", dt.config_change, "f", shipped, {}, {})
    raises("invalid_param", dt.config_change, "f", shipped, {}, ["a"])


# ============================================================================
# 4 — agentLog
# ============================================================================
SECRET = "Which ion carries the upstroke SECRET-FIELD-TEXT"


def test4_agent_log():
    assert dt.should_log("bulkAddNotes", {"notes": []})
    assert not dt.should_log("bulkAddNotes", {"notes": [], "dryRun": True})
    assert dt.should_log("bulkAddNotes", {"notes": [], "dryRun": False})
    assert not dt.should_log("notesSlim", {})
    assert not dt.should_log("addonConfig", {"folder": "x"})
    assert dt.should_log("addonConfig", {"folder": "x", "set": {"a": 1}})
    assert dt.should_log("addNote", {"note": {}}) and dt.should_log("deleteNotes", {"notes": [1]})
    assert not dt.should_log("multi", {"actions": []})
    assert dt.should_log("guiUndo", None)

    params = {"notes": [{"fields": {"Front": SECRET}}], "undoLabel": "my label", "apiKeyish": "pw"}
    result = {"added": [1, 2, 3], "skipped": [], "suspended": [], "undoEntry": "Agent Connect: my label",
              "flag": True, "count": 7, "text": SECRET}
    entry = dt.agent_log_entry("bulkAddNotes", params, result, now_ms=1000)
    assert entry == {"ts": 1000, "action": "bulkAddNotes",
                     "paramKeys": ["apiKeyish", "notes", "undoLabel"],
                     "counts": {"added": 3, "skipped": 0, "suspended": 0, "count": 7},
                     "undoEntry": "Agent Connect: (custom label)"}, entry
    assert "my label" not in json.dumps(entry)
    default = dt.agent_log_entry("bulkAddNotes", {"notes": []},
                                 {"undoEntry": "Agent Connect: Bulk Add"}, now_ms=1)
    assert default["undoEntry"] == "Agent Connect: Bulk Add", default
    blob = json.dumps(entry)
    assert SECRET not in blob and "pw" not in blob.replace("paramKeys", "")
    assert dt.agent_log_entry("addNotes", {"notes": []}, [1, None, 3])["counts"] == {"items": 3}
    assert dt.agent_log_entry("addNote", {"note": {}}, 1234)["counts"] == {}
    web_entry = dt.agent_log_entry("guiWebEval", {"js": SECRET}, {"ok": True, "value": 42, "elapsedMs": 3})
    assert web_entry["counts"] == {} and SECRET not in json.dumps(web_entry)

    folder = os.path.join(SCRATCH, "agentlog")
    log = dt.AgentLog(folder, max_bytes=600)
    for i in range(12):
        log.append(dt.agent_log_entry("bulkAddTags", {"noteIds": [1]}, {"updated": [i]}, now_ms=i))
    assert os.path.exists(log.old_path), "rotation did not happen"
    assert os.path.getsize(log.path) <= 600
    rows, total = log.read(limit=3)
    assert [r["ts"] for r in rows] == [11, 10, 9] and total <= 12, (rows, total)
    rows, total = log.read(limit=50, since_ms=10)
    assert [r["ts"] for r in rows] == [11, 10] and total == 2
    with open(log.path, "a") as fh:
        fh.write("not json\n")
    assert log.read(limit=1)[0][0]["ts"] == 11

    # the wrapper hook: config off suppresses, failures never raise
    orig = dt.AGENT_LOG
    dt.AGENT_LOG = dt.AgentLog(os.path.join(SCRATCH, "hooklog"))
    try:
        b = Bridge()
        with_settings({}, lambda: b._plusAgentLogRecord("bulkAddTags", {"noteIds": [1]}, {"updated": [1]}))
        with_settings({}, lambda: b._plusAgentLogRecord("bulkAddTags", {"dryRun": True}, {}))
        with_settings({"agentLog": False}, lambda: b._plusAgentLogRecord("bulkAddTags", {}, {}))
        assert dt.AGENT_LOG.read()[1] == 1
        out = with_settings({}, lambda: b.agentLog(limit=5))
        assert out["total"] == 1 and out["enabled"] is True and out["file"] == "agent_log.jsonl"
        raises("invalid_param", b.agentLog, limit=0)
        dt.AGENT_LOG = None  # broken logger: still no exception
        b._plusAgentLogRecord("bulkAddTags", {}, {})
    finally:
        dt.AGENT_LOG = orig

    # lockstep: every Plus action with a preserves line is logged or excused
    plus_logged = dt.AGENT_LOG_PLUS_WRITES
    assert plus_logged <= set(core.PLUS_ACTIONS), sorted(plus_logged - set(core.PLUS_ACTIONS))
    assert set(core.PLUS_ACTION_PRESERVES) == plus_logged | set(dt.AGENT_LOG_NOT_LOGGED), \
        sorted(set(core.PLUS_ACTION_PRESERVES) ^ (plus_logged | set(dt.AGENT_LOG_NOT_LOGGED)))
    assert not plus_logged & set(dt.AGENT_LOG_NOT_LOGGED)
    # every upstream write name is a real upstream action
    init = read("connect_plus", "__init__.py")
    for name in dt.AGENT_LOG_UPSTREAM_WRITES:
        assert "def %s(" % name in init, name


# ============================================================================
# 5 — gating
# ============================================================================
def test5_gating():
    b = Bridge()
    calls = (("guiWebEval", {"js": None}), ("guiMenuAction", {"path": 5}),
             ("guiDialogAction", {"window": None}),
             ("addonSetEnabled", {"folder": None, "enabled": "x"}))
    for name, kwargs in calls:
        msg = with_settings({"devTools": False}, lambda: raises(
            "dev_tools_disabled", getattr(b, name), **kwargs))
        assert "'devTools'" in msg and name in msg and "apiKey" in msg, msg
        # a non-boolean config value is not 'on'
        with_settings({"devTools": "true"}, lambda: raises(
            "dev_tools_disabled", getattr(b, name), **kwargs))
        # on: the gate passes and parameter validation answers instead
        with_settings({"devTools": True}, lambda: raises("invalid_param", getattr(b, name), **kwargs))
    # addonConfig: reads are never gated; set is (needs the main window first)
    orig_aqt = util_mod.aqt
    try:
        class Mgr:
            def allAddons(self):
                return ["x"]

        util_mod.aqt = types.SimpleNamespace(mw=types.SimpleNamespace(addonManager=Mgr()))
        Mgr.getConfig = lambda self, f: {"k": 1}
        assert with_settings({"devTools": False}, lambda: b.addonConfig("x"))["config"] == {"k": 1}
        with_settings({"devTools": False}, lambda: raises(
            "dev_tools_disabled", b.addonConfig, "x", set={"k": 2}))
        raises("not_found", b.addonConfig, "nope")
        # Agent Connect's own config and enable flag are refused even when on
        Mgr.allAddons = lambda self: ["connect_plus", "x"]
        with_settings({"devTools": True}, lambda: raises(
            "validation_error", b.addonConfig, "connect_plus", set={"devTools": False}))
        with_settings({"devTools": True}, lambda: raises(
            "validation_error", b.addonSetEnabled, "connect_plus", False))
        util_mod.aqt = types.SimpleNamespace(mw=None)
        raises("collection_unavailable", b.guiWindows)
        raises("collection_unavailable", b.guiScreenshot)
    finally:
        util_mod.aqt = orig_aqt
    msg = raises("dev_tools_disabled", dt.gate, None, "guiWebEval")
    dt.gate(True, "guiWebEval")


# ============================================================================
# 6 — matching, JS wrapper, decoding
# ============================================================================
def test6_matching_and_js():
    assert dt.normalize_label("&Check Database") == "check database"
    assert dt.normalize_label("Create Filtered Deck...\tF") == "create filtered deck"
    assert dt.normalize_label("Save && Close…") == "save & close"
    assert dt.display_label("&Tools") == "Tools"
    items = [(("File", "Exit"), 1), (("Tools", "Check Database"), 2),
             (("Tools", "Create Filtered Deck..."), 3), (("Help", "About Anki..."), 4)]
    assert dt.match_menu_path("tools/check database", items) == 2
    assert dt.match_menu_path(" Tools / Create Filtered Deck ", items) == 3
    assert dt.match_menu_path("Help/About", items) is None   # exact segments only
    assert dt.match_menu_path("/", items) is None
    labels = ["OK", "Cancel", "Copy Debug Info", "Close", "Help"]
    assert dt.match_button("ok", labels) == 0
    assert dt.match_button("debug", labels) == 2
    assert dt.match_button("c", labels) is None             # ambiguous substring
    assert dt.match_button("Close", labels) == 3            # exact beats substring
    assert dt.match_button("nope", labels) is None

    src = 'var s = "</script>\\"\'"; s.length'
    js = dt.eval_js(src, "ac1")
    assert json.dumps(src) in js and '"ac1"' in js and "(0,eval)" in js
    assert '"ac1"' in dt.poll_js("ac1")
    assert dt.decode_eval_result('{"ok":true,"value":42}') == {"ok": True, "value": 42}
    assert dt.decode_eval_result(None)["ok"] is False
    assert dt.decode_eval_result("{bad")["ok"] is False
    big = json.dumps({"ok": True, "value": "x" * (dt.WEB_EVAL_RESULT_CAP + 10)})
    out = dt.decode_eval_result(big)
    assert out["truncated"] is True and out["totalChars"] == len(big)
    assert len(out["preview"]) == dt.WEB_EVAL_PREVIEW and out["value"] is None
    err = dt.decode_eval_result(json.dumps({"ok": False, "error": "E", "stack": "s" * 5000}))
    assert len(err["stack"]) <= 2001
    raises("invalid_param", dt.check_int, True, "x", 0, 5)
    raises("invalid_param", dt.check_since, -1)
    assert dt.check_int(None, "limit", 1, 5, default=3) == 3


# ============================================================================
# 7 — Qt helpers offscreen
# ============================================================================
def test7_qt_helpers():
    from aqt import qt
    app = qt.QApplication.instance() or qt.QApplication([])
    main = qt.QWidget()
    main.setWindowTitle("Main Win")
    main.setStyleSheet("background: rgb(255, 0, 0);")
    main.setGeometry(100, 100, 300, 200)
    main.show()
    over = qt.QWidget(None, qt.Qt.WindowType.FramelessWindowHint | qt.Qt.WindowType.Tool)
    over.setStyleSheet("background: rgb(0, 255, 0);")
    over.setGeometry(300, 200, 50, 50)    # inside main at (200, 100)
    over.show()
    box = qt.QMessageBox(qt.QMessageBox.Icon.Warning, "", "Something broke in my_addon")
    box.addButton("Copy Debug Info", qt.QMessageBox.ButtonRole.ActionRole)
    box.addButton(qt.QMessageBox.StandardButton.Close)
    box.setGeometry(700, 700, 200, 100)   # not over main
    box.show()
    app.processEvents()
    try:
        drawn = dt.overlay_windows(main)
        assert over in drawn and box not in drawn, drawn
        png, w, h = dt.grab_png(main, None, drawn)
        img = qt.QImage.fromData(png)
        assert (w, h) == (300, 200) and img.width() == 300
        assert qt.QColor(img.pixel(220, 120)).green() > 200, "overlay not painted"
        assert qt.QColor(img.pixel(20, 20)).red() > 200
        # a dialog over Anki's window: neither its parent nor the main window
        # is painted on top of it (that blanked the first error-dialog shot)
        child = qt.QDialog(main)
        child.setGeometry(280, 180, 110, 80)   # under the green overlay too
        child.show()
        app.processEvents()
        assert child in dt.overlay_windows(main)
        assert main not in dt.overlay_windows(child), "a parent painted over its dialog"
        assert main not in dt.overlay_windows(box, main) and over in dt.overlay_windows(child)
        child.close()
        png, w, h = dt.grab_png(main, 150)
        assert w == 150 and h == 100
        assert dt.find_windows("main w", None) == [main]
        assert dt.find_windows("QMessageBox", None) == [box]          # by class name
        assert dt.find_windows("my_addon", None) == [box]             # by message text
        assert dt.find_windows("Main Win", main, include_main=False) == []
        info = dt.window_info(box, main)
        assert info["className"] == "QMessageBox" and "my_addon" in info["text"]
        labels = [dt.display_label(b.text()) for b in dt.dialog_buttons(box)]
        assert "Close" in labels and "Copy Debug Info" in labels, labels
        bar = qt.QMenuBar()
        tools = bar.addMenu("&Tools")
        tools.addAction("&Check Database")
        tools.addSeparator()
        sub = tools.addMenu("More")
        sub.addAction("Deep &Item...")
        paths = ["/".join(p) for p, _ in dt.menu_items(bar)]
        assert paths == ["Tools/Check Database", "Tools/More/Deep Item..."], paths
        assert dt.match_menu_path("tools/more/deep item", dt.menu_items(bar)).text() == "Deep &Item..."
        # default screenshot folder pruning keeps the newest N
        orig = dt.USER_FILES
        dt.USER_FILES = os.path.join(SCRATCH, "uf")
        try:
            folder = os.path.dirname(dt.default_screenshot_path())
            for i in range(5):
                open(os.path.join(folder, "shot-2026%04d.png" % i), "wb").close()
            dt.prune_screenshots(keep=2)
            assert sorted(os.listdir(folder)) == ["shot-20260003.png", "shot-20260004.png"]
        finally:
            dt.USER_FILES = orig
        raises("invalid_param", dt.check_screenshot_path, "relative.png")
        raises("invalid_param", dt.check_screenshot_path, os.path.join(SCRATCH, "x.jpg"))
        raises("not_found", dt.check_screenshot_path, os.path.join(SCRATCH, "missing", "x.png"))
    finally:
        for widget in (box, over, main):
            widget.close()


# ============================================================================
# 8 — sandbox tool (no launch)
# ============================================================================
def test8_sandbox_tool():
    real = os.path.expanduser("~/Library/Application Support/Anki2")
    for bad in (real, os.path.join(real, "x"), os.path.join(real, "addons21", "..", "y")):
        raises_sb(sbx.check_base_safe, bad)
    link = os.path.join(SCRATCH, "sneaky")
    os.symlink(real, link)   # a symlink INTO the real folder is caught by realpath
    raises_sb(sbx.check_base_safe, os.path.join(link, "base"))
    sbx.check_base_safe(os.path.join(SCRATCH, "fine", "base"))
    for port in (8765, 8766, 80, "8767", 70000):
        raises_sb(sbx.check_port, port)
    assert sbx.check_port(8767) == 8767
    for name in ("", "../x", "a/b", "x" * 60, "-lead"):
        raises_sb(sbx.check_name, name)
    os.environ["AGENT_CONNECT_SANDBOX_HOME"] = link
    try:
        raises_sb(sbx.Sandbox, "t")   # a home inside Anki2 is refused too
    finally:
        os.environ["AGENT_CONNECT_SANDBOX_HOME"] = os.path.join(SCRATCH, "home")

    script = sbx.launch_script("t1", "/tmp/sb/base", "/X/app_packages")
    assert 'aqt.AnkiApp.KEY = "agent-connect-sandbox-t1-%d" % os.getpid()' in script
    assert "sys.path.insert(0, '/X/app_packages')" in script
    assert 'sys.argv = ["anki", "-b", \'/tmp/sb/base\', "-l", "en_US"]' in script
    compile(script, "launch.py", "exec")
    fake = {"HOME": "/h", "PATH": "/p", "USER": "u", "TMPDIR": "/t/", "SECRET_TOKEN": "s",
            "DEBUG": "1", "ANKI_BASE": "/real"}
    env = sbx.launch_env(environ=fake)
    assert env["QT_QPA_PLATFORM"] == "offscreen" and env["HTTPS_PROXY"] == sbx.DEAD_PROXY
    assert "--proxy-server=127.0.0.1:9" in env["QTWEBENGINE_CHROMIUM_FLAGS"]
    assert "SECRET_TOKEN" not in env and "DEBUG" not in env and "ANKI_BASE" not in env
    online = sbx.launch_env(visible=True, online=True, environ=fake)
    assert "QT_QPA_PLATFORM" not in online and "HTTPS_PROXY" not in online
    assert "proxy-server" not in online["QTWEBENGINE_CHROMIUM_FLAGS"]
    assert sbx.launch_env(environ=dict(fake, TMPDIR="/" + "x" * 90))["TMPDIR"] == "/tmp"

    src = os.path.join(SCRATCH, "src", "my_addon")
    os.makedirs(os.path.join(src, "user_files"))
    os.makedirs(os.path.join(src, "__pycache__"))
    for rel in ("__init__.py", "config.json", "user_files/secret.txt", "meta.json", "__pycache__/x.pyc"):
        with open(os.path.join(src, rel), "w") as fh:
            fh.write("{}")
    addons = os.path.join(SCRATCH, "home", "addons21")
    os.makedirs(addons)
    assert sbx.copy_addon(src, addons) == "my_addon"
    assert sorted(os.listdir(os.path.join(addons, "my_addon"))) == ["__init__.py", "config.json"]
    for forbidden in ("1322529746", "connect_plus"):
        bad = os.path.join(SCRATCH, "src", forbidden)
        os.makedirs(bad)
        open(os.path.join(bad, "__init__.py"), "w").close()
        raises_sb(sbx.copy_addon, bad, addons)

    pkgfile = os.path.join(SCRATCH, "ac.ankiaddon")
    names = sbx.build_package(os.path.join(REPO, "connect_plus"), pkgfile)
    assert "manifest.json" in names and "devtools.py" in names and "meta.json" not in names
    assert all("/" not in n and not n.endswith(".pyc") for n in names), names
    folder, manifest = sbx.install_package(pkgfile, addons)
    assert folder == "agent_connect" == manifest["package"]
    meta = json.load(open(os.path.join(addons, folder, "meta.json")))
    assert meta["name"] == "Agent Connect" and meta["min_point_version"] == manifest["min_point_version"]
    sbx.configure_agent_connect(addons, folder, 8767)
    meta = json.load(open(os.path.join(addons, folder, "meta.json")))
    assert meta["config"] == {"webBindPort": 8767, "devTools": True, "webBindAddress": "127.0.0.1"}
    assert meta["name"] == "Agent Connect"
    # reinstall keeps user_files + meta.json; unsafe members are skipped
    os.makedirs(os.path.join(addons, folder, "user_files"))
    open(os.path.join(addons, folder, "user_files", "keep.txt"), "w").close()
    evil = os.path.join(SCRATCH, "evil.ankiaddon")
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"package": "agent_connect", "name": "Agent Connect"}))
        zf.writestr("__init__.py", "")
        zf.writestr("../escape.txt", "x")
    sbx.install_package(evil, addons)
    assert os.path.exists(os.path.join(addons, folder, "user_files", "keep.txt"))
    assert not os.path.exists(os.path.join(addons, "escape.txt"))
    assert json.load(open(os.path.join(addons, folder, "meta.json")))["config"]["devTools"] is True
    nomani = os.path.join(SCRATCH, "nomani.ankiaddon")
    with zipfile.ZipFile(nomani, "w") as zf:
        zf.writestr("__init__.py", "")
    raises_sb(sbx.install_package, nomani, addons)
    hub = os.path.join(SCRATCH, "hub.ankiaddon")
    with zipfile.ZipFile(hub, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"package": "1322529746"}))
    raises_sb(sbx.install_package, hub, addons)

    # ownership check: a live pid that is NOT running this sandbox's launch.py
    sb = sbx.Sandbox("own")
    assert sb.owns(os.getpid()) is False and sb.owns(None) is False
    try:
        sbx.api(8766, "plusInfo")
        raise AssertionError("api() must refuse port 8766")
    except sbx.SandboxError:
        pass


def test10_parallel_sandboxes():
    """Several agents creating sandboxes at once get distinct, free ports from
    one machine-wide registry, skip reserved and busy ports, and get names."""
    import socket
    import subprocess
    tool = os.path.join(REPO, "tools", "anki_sandbox.py")
    ports_dir = os.path.join(SCRATCH, "ports")
    homes = [os.path.join(SCRATCH, "par", "h%d" % i) for i in range(6)]

    def env_for(home):
        env = dict(os.environ, AGENT_CONNECT_SANDBOX_HOME=home, AGENT_CONNECT_PORTS_DIR=ports_dir)
        return env

    def create(home, *extra):
        return subprocess.Popen([sys.executable, "-I", tool, "create"] + list(extra),
                                env=env_for(home), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    procs = [create(h) for h in homes]          # six agents, same instant
    outs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outs.append(json.loads(out))
    ports = [o["port"] for o in outs]
    assert len(set(ports)) == 6, ports
    assert all(p in sbx.AUTO_PORTS and p not in sbx.RESERVED_PORTS for p in ports), ports
    assert all(o["created"].startswith("sb-") for o in outs), outs
    reg = json.load(open(os.path.join(ports_dir, "ports.json")))
    assert sorted(int(p) for p in reg) == sorted(ports)

    # a port something else is listening on is skipped
    squat = socket.socket()
    free = next(p for p in sbx.AUTO_PORTS if p not in ports and not sbx.port_busy(p))
    squat.bind(("127.0.0.1", free))
    squat.listen(1)
    # a listener that never accepts still counts as busy once its backlog is
    # full (a connect-only probe got this wrong in the live 3-agent run)
    # (repeated connect probes flip to "free": [True, False, True, False, ...])
    assert all(sbx.port_busy(free) for _ in range(6))
    try:
        proc = create(homes[0], "named")
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        got = json.loads(out)
        assert got["created"] == "named" and got["port"] != free and got["port"] not in ports
    finally:
        squat.close()
    # asking for a port another agent's sandbox holds is refused, with advice
    proc = create(homes[1], "clash", "--port", str(ports[0]))
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 2 and "already used by sandbox" in err, err
    assert not os.path.exists(os.path.join(homes[1], "clash"))   # no half-made folder
    # destroying frees the port; a vanished folder drops out of the registry
    proc = subprocess.run([sys.executable, "-I", tool, "destroy", outs[2]["created"]],
                          env=env_for(homes[2]), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    shutil.rmtree(os.path.join(homes[3], outs[3]["created"]))
    proc = subprocess.run([sys.executable, "-I", tool, "status"], env=env_for(homes[0]),
                          capture_output=True, text=True, timeout=60)
    status = json.loads(proc.stdout)
    others = {o["port"] for o in status["otherHomes"]}
    assert ports[2] not in others and ports[3] not in others, status
    assert {ports[1], ports[4], ports[5]} <= others, status
    assert {r["name"] for r in status["sandboxes"]} == {outs[0]["created"], "named"}
    on_disk = json.load(open(os.path.join(ports_dir, "ports.json")))
    assert str(ports[2]) not in on_disk, on_disk   # destroy really removed it from the file


def test11_helpers_ship_in_the_download():
    """The .ankiaddon carries tools/ac.py + tools/anki_sandbox.py, and the
    sandbox tool works when run from an installed add-on (AnkiWeb folder name)."""
    import subprocess
    src = os.path.join(REPO, "connect_plus")
    pkg = os.path.join(SCRATCH, "ac-181.ankiaddon")
    names = sbx.build_package(src, pkg, sbx.agent_connect_extras(src))
    for need in ("LICENSE", "tools/ac.py", "tools/anki_sandbox.py", "__init__.py", "manifest.json"):
        assert need in names, (need, names)
    assert not any(n.startswith("user_files") or n == "meta.json" or "__pycache__" in n
                   for n in names), names
    assert sbx.agent_connect_extras(os.path.join(SCRATCH, "src", "my_addon")) == ()
    # install it the way AnkiWeb does: a numeric folder with the user's own files
    inst = os.path.join(SCRATCH, "inst", "addons21", "333760925")
    with zipfile.ZipFile(pkg) as zf:
        zf.extractall(inst)
    os.makedirs(os.path.join(inst, "user_files"))
    with open(os.path.join(inst, "user_files", "agent-log.jsonl"), "w") as fh:
        fh.write("private")
    with open(os.path.join(inst, "meta.json"), "w") as fh:
        json.dump({"config": {"apiKey": "secret"}}, fh)
    tool = os.path.join(inst, "tools", "anki_sandbox.py")
    env = dict(os.environ, AGENT_CONNECT_SANDBOX_HOME=os.path.join(SCRATCH, "insthome"),
               AGENT_CONNECT_PORTS_DIR=os.path.join(SCRATCH, "instports"))

    def tool_run(*args, **extra_env):
        return subprocess.run([sys.executable, "-I", tool] + list(args),
                              env=dict(env, **extra_env), capture_output=True, text=True,
                              timeout=60)

    made = tool_run("create")
    assert made.returncode == 0, made.stderr
    out = json.loads(made.stdout)
    assert out["agentConnect"] == "333760925 (dir)", out
    copied = os.path.join(env["AGENT_CONNECT_SANDBOX_HOME"], out["created"], "base",
                          "addons21", "333760925")
    assert os.path.isfile(os.path.join(copied, "core.py"))
    assert os.path.isfile(os.path.join(copied, "tools", "ac.py"))
    assert not os.path.exists(os.path.join(copied, "user_files", "agent-log.jsonl"))
    meta = json.load(open(os.path.join(copied, "meta.json")))
    assert meta["config"] == {"webBindPort": out["port"], "devTools": True,
                              "webBindAddress": "127.0.0.1"}, meta   # not the user's apiKey
    # a second Agent Connect can't sneak in under its AnkiWeb folder name
    clash = tool_run("create", "two", "--addon", inst)
    assert clash.returncode == 2 and "installed automatically" in clash.stderr, clash.stderr
    # package never writes into the installed add-on's folder
    built = tool_run("package")
    assert built.returncode == 0, built.stderr
    assert not os.path.realpath(json.loads(built.stdout)["package"]).startswith(
        os.path.realpath(inst)), built.stdout
    # off macOS (no Anki.app) start says so plainly
    nomac = tool_run("start", out["created"], AGENT_CONNECT_ANKI_APP=os.path.join(SCRATCH, "none"))
    assert nomac.returncode == 2 and "macOS for now" in nomac.stderr, nomac.stderr


def raises_sb(fn, *args):
    try:
        fn(*args)
    except sbx.SandboxError:
        return
    raise AssertionError("expected SandboxError from %s%r" % (fn.__name__, args))


# ============================================================================
# 9 — web.py nested-loop client survival
# ============================================================================
def test9_advance_clients_reentrancy():
    server = web.WebServer(lambda req: None)
    late = types.SimpleNamespace(advance=lambda: True, name="late")

    class Busy:
        name = "busy"

        nested = False

        def advance(self):
            # the handler runs a nested loop once: another client arrives and
            # the server advances re-entrantly
            if not self.nested:
                self.nested = True
                server.clients.append(late)
                server.advanceClients()
            return True

    done = types.SimpleNamespace(advance=lambda: False, name="done")
    server.clients = [Busy(), done]
    server.advanceClients()
    names = [c.name for c in server.clients]
    assert names == ["busy", "late"], names


run("1  registration, docs, config + lockstep", test1_registration)
run("2  traceback attribution + error ring chaining", test2_attribution_and_ring)
run("3  addonConfig change validation + diff", test3_config_change)
run("4  agentLog: should_log, privacy, rotation, hook, lockstep", test4_agent_log)
run("5  gating: devTools refusals come first", test5_gating)
run("6  label/menu/button matching, JS wrapper, decoding", test6_matching_and_js)
run("7  Qt helpers offscreen: grab+overlays, windows, menus", test7_qt_helpers)
run("8  sandbox tool: refusals, launch.py/env, copy, package", test8_sandbox_tool)
run("9  web.py keeps clients accepted in a nested loop", test9_advance_clients_reentrancy)
run("10 parallel sandboxes: distinct free ports, names, registry", test10_parallel_sandboxes)
run("11 helper scripts ship in the download; tool runs from an installed add-on", test11_helpers_ship_in_the_download)

shutil.rmtree(SCRATCH, ignore_errors=True)
print("\n===== SUMMARY =====")
n_pass = sum(1 for _, ok in RESULTS if ok)
for name, ok in RESULTS:
    print("%s  %s" % ("PASS" if ok else "FAIL", name))
print("%d/%d passed" % (n_pass, len(RESULTS)))
sys.exit(0 if n_pass == len(RESULTS) else 1)
