# Headless verification for SPEC 35 (spec revision 23, v1.7.0): restartAnki.
#
# Run with: <anki-venv>/bin/python headless_restart_test.py
#
# NOTHING IS RESTARTED. The helper shell script runs FOR REAL, but against a
# throwaway child process and with /usr/bin/touch on a scratch file standing
# in for /usr/bin/open. The wrapper runs with a fake main window, a fake
# Popen and a fake QTimer, so no Anki is closed and no app is opened.
#
#   1. registration: action list, summary/returns/preserves, recipe,
#      plusInfo.instance
#   2. relaunch target: outermost .app, bundle-id fallback, open argv
#   3. the real helper script: waits while the pid lives, launches once it
#      exits, gives up without launching
#   4. params and errors: bad types, off macOS, no window, the sync guard
#   5. dryRun: exact shape, nothing spawned or scheduled, reopenSyncs
#   6. scheduled path: argv, timers, close, the sync shadow, already_scheduled,
#      abandon restores everything, syncOnClose=true, Popen failure

import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = "ancp_restart_pkg"

SCRATCH = (os.environ.get("ANCP_TEST_SCRATCH")
           or tempfile.mkdtemp(prefix="ancp_test_restart_"))
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), \
    "scratch dir must not be under ~/Library"
assert "Anki2" not in SCRATCH
if os.path.exists(SCRATCH):
    shutil.rmtree(SCRATCH)
os.makedirs(SCRATCH)
sys.dont_write_bytecode = True


def load_plus():
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [os.path.join(REPO, "connect_plus")]
        pkg.__package__ = PKG
        sys.modules[PKG] = pkg
    return importlib.import_module(PKG + ".plus")


plus = load_plus()
util_mod = sys.modules[PKG + ".util"]
pcore = sys.modules[PKG + ".core"]
import aqt.qt  # noqa: E402  (plus.py imports QTimer from here at call time)

RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append((name, True, ""))
        print("PASS  %s" % name)
    except Exception:
        tb = traceback.format_exc()
        RESULTS.append((name, False, tb))
        print("FAIL  %s\n%s" % (name, tb))


def raises(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Exception as e:
        assert str(e).startswith("[%s] " % code), str(e)
        return str(e)
    raise AssertionError("expected [%s]" % code)


class FakePm:
    def __init__(self, auto, logged_in):
        self.auto = auto
        self.auth = object() if logged_in else None

    def auto_syncing_enabled(self):
        return self.auto

    def sync_auth(self):
        return self.auth


class FakeMw:
    def __init__(self, col=True, auto=True, logged_in=True):
        self.col = object() if col else None
        self.pm = FakePm(auto, logged_in)
        self.closed = 0
        self.sync_seen = None

    def can_auto_sync(self):  # the real method restartAnki shadows
        return True

    def close(self):
        self.closed += 1
        self.sync_seen = self.can_auto_sync()


class FakeTimer:
    calls = []

    @classmethod
    def singleShot(cls, ms, fn):
        cls.calls.append((ms, fn))


class FakePopen:
    made = []
    fail = None

    def __init__(self, argv, **kwargs):
        if FakePopen.fail is not None:
            raise FakePopen.fail
        self.argv, self.kwargs, self.polled = argv, kwargs, 0
        FakePopen.made.append(self)

    def poll(self):
        self.polled += 1
        return 1


class Bridge(plus.PlusMixin):
    pass


REAL_AQT = util_mod.aqt
REAL_TIMER = aqt.qt.QTimer
REAL_POPEN = plus.subprocess.Popen
REAL_PLATFORM = sys.platform


def world(**mw_kwargs):
    mw = FakeMw(**mw_kwargs)
    util_mod.aqt = types.SimpleNamespace(mw=mw)
    FakeTimer.calls, FakePopen.made, FakePopen.fail = [], [], None
    aqt.qt.QTimer = FakeTimer
    plus.subprocess.Popen = FakePopen
    return mw, Bridge()


def unworld():
    util_mod.aqt = REAL_AQT
    aqt.qt.QTimer = REAL_TIMER
    plus.subprocess.Popen = REAL_POPEN
    sys.platform = REAL_PLATFORM


# ============================================================================
# 1 — registration
# ============================================================================
def test1_registration():
    assert "restartAnki" in pcore.PLUS_ACTIONS
    assert pcore.PLUS_ACTIONS[-1] == "plusInfo"
    for table in (pcore.PLUS_ACTION_SUMMARIES, pcore.PLUS_ACTION_RETURNS,
                  pcore.PLUS_ACTION_PRESERVES):
        assert table.get("restartAnki"), "restartAnki missing from a doc table"
    recipes = {r["name"]: r for r in pcore.PLUS_RECIPES}
    assert recipes["restart and wait"]["example"]["action"] == "restartAnki"
    orig = util_mod.setting  # headless: no addonManager to read config from
    util_mod.setting = lambda key: util_mod.DEFAULT_CONFIG[key]
    try:
        info = Bridge().plusInfo()
    finally:
        util_mod.setting = orig
    assert info["actionDocs"]["restartAnki"]["params"] == "syncOnClose=false, dryRun=false", \
        info["actionDocs"]["restartAnki"]["params"]
    assert info["instance"]["pid"] == os.getpid()
    loaded = info["instance"]["loadedMs"]
    assert isinstance(loaded, int) and 0 <= time.time() * 1000 - loaded < 600000
    assert "instance" in pcore.PLUS_ACTION_RETURNS["plusInfo"]


# ============================================================================
# 2 — relaunch target
# ============================================================================
def test2_relaunch_target():
    assert plus._restart_relaunch_target("/Applications/Anki.app/Contents/MacOS/Anki") == \
        {"app": "/Applications/Anki.app"}
    nested = ("/Applications/Anki.app/Contents/Frameworks/Python.framework/Versions/3.13/"
              "Resources/Python.app/Contents/MacOS/Python")
    assert plus._restart_relaunch_target(nested) == {"app": "/Applications/Anki.app"}
    assert plus._restart_relaunch_target("/Users/someone/venv/bin/python") == \
        {"bundleId": "net.ankiweb.anki"}
    assert plus._restart_open_argv({"app": "/Applications/Anki.app"}) == \
        ["/usr/bin/open", "/Applications/Anki.app"]
    assert plus._restart_open_argv({"bundleId": "net.ankiweb.anki"}) == \
        ["/usr/bin/open", "-b", "net.ankiweb.anki"]


# ============================================================================
# 3 — the real helper script
# ============================================================================
def helper(pid, secs, marker):
    return REAL_POPEN(["/bin/sh", "-c", plus.RESTART_HELPER_SCRIPT, "agent-connect-restart",
                       str(pid), str(secs), "/usr/bin/touch", marker],
                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, start_new_session=True)


def test3_helper_script():
    # launches once the pid is gone, never while it lives
    marker = os.path.join(SCRATCH, "launched")
    child = REAL_POPEN([sys.executable, "-c", "import time; time.sleep(1.5)"])
    proc = helper(child.pid, 10, marker)
    time.sleep(0.8)
    assert not os.path.exists(marker), "launched while the old process was alive"
    child.wait()  # reaped: a zombie would still answer kill -0
    exited = time.time()
    assert proc.wait(timeout=10) == 0
    assert os.path.exists(marker)
    assert time.time() - exited >= 0.9, "did not wait the extra second"

    # gives up without launching when the pid outlives giveUpSecs
    marker2 = os.path.join(SCRATCH, "never")
    child = REAL_POPEN([sys.executable, "-c", "import time; time.sleep(6)"])
    try:
        proc = helper(child.pid, 1, marker2)
        assert proc.wait(timeout=8) == 1
        assert not os.path.exists(marker2), "launched although Anki never exited"
    finally:
        child.kill()
        child.wait()


# ============================================================================
# 4 — params and errors
# ============================================================================
def test4_params_and_errors():
    try:
        mw, bridge = world()
        raises("invalid_param", bridge.restartAnki, syncOnClose="yes")
        raises("invalid_param", bridge.restartAnki, dryRun=1)
        raises("invalid_param", bridge.restartAnki, sync=True)

        sys.platform = "win32"
        message = raises("validation_error", bridge.restartAnki)
        assert "macOS" in message
        sys.platform = REAL_PLATFORM

        util_mod.aqt = types.SimpleNamespace(mw=None)
        raises("collection_unavailable", bridge.restartAnki)
        util_mod.aqt = types.SimpleNamespace(mw=mw)

        bridge._plusSyncJobState = {"state": "syncing", "startedMs": int(time.time() * 1000)}
        raises("sync_in_progress", bridge.restartAnki)
        bridge._plusSyncJobState = None

        assert FakePopen.made == [] and FakeTimer.calls == [] and mw.closed == 0
        assert getattr(bridge, "_plusRestart", None) is None
    finally:
        unworld()


# ============================================================================
# 5 — dryRun
# ============================================================================
def test5_dry_run():
    try:
        mw, bridge = world()
        result = bridge.restartAnki(dryRun=True)
        assert result == {
            "dryRun": True, "wouldRestart": True, "pid": os.getpid(),
            "relaunch": plus._restart_relaunch_target(sys.executable),
            "syncOnClose": False, "reopenSyncs": True, "giveUpSecs": 90,
        }, result
        assert FakePopen.made == [] and FakeTimer.calls == [] and mw.closed == 0
        assert getattr(bridge, "_plusRestart", None) is None
        assert bridge.restartAnki(dryRun=True, syncOnClose=True)["syncOnClose"] is True

        for kwargs, want in (({"auto": False}, False), ({"logged_in": False}, False),
                             ({"col": False}, False)):
            mw, bridge = world(**kwargs)
            assert bridge.restartAnki(dryRun=True)["reopenSyncs"] is want, kwargs
    finally:
        unworld()


# ============================================================================
# 6 — the scheduled path
# ============================================================================
def test6_scheduled():
    try:
        mw, bridge = world()
        relaunch = plus._restart_relaunch_target(sys.executable)
        result = bridge.restartAnki()
        assert result == {
            "scheduled": True, "pid": os.getpid(), "relaunch": relaunch,
            "syncOnClose": False, "reopenSyncs": True, "closeInMs": 500, "giveUpSecs": 90,
        }, result
        [made] = FakePopen.made
        assert made.argv == (["/bin/sh", "-c", plus.RESTART_HELPER_SCRIPT,
                              "agent-connect-restart", str(os.getpid()), "90"]
                             + plus._restart_open_argv(relaunch)), made.argv
        assert made.kwargs["start_new_session"] is True
        for stream in ("stdin", "stdout", "stderr"):
            assert made.kwargs[stream] is subprocess.DEVNULL
        assert [ms for ms, _ in FakeTimer.calls] == [500, 95000]
        assert mw.closed == 0, "closed before the answer went out"

        # a second call while pending: data, not an error, nothing new
        assert bridge.restartAnki() == {"scheduled": False, "reason": "already_scheduled",
                                        "pid": os.getpid()}
        assert len(FakePopen.made) == 1 and len(FakeTimer.calls) == 2

        close, abandon = FakeTimer.calls[0][1], FakeTimer.calls[1][1]
        close()
        assert mw.closed == 1 and mw.sync_seen is False, "close-time sync was not skipped"
        # still running at the give-up deadline = the quit was cancelled
        abandon()
        assert "can_auto_sync" not in mw.__dict__ and mw.can_auto_sync() is True
        assert made.polled == 1
        assert getattr(bridge, "_plusRestart", None) is None
        close()  # a stale close timer after an abandon does nothing
        assert mw.closed == 1
        assert bridge.restartAnki()["scheduled"] is True, "a new restart was refused"

        # syncOnClose=true: the quit is exactly a human's
        mw, bridge = world()
        assert bridge.restartAnki(syncOnClose=True)["syncOnClose"] is True
        FakeTimer.calls[0][1]()
        assert mw.closed == 1 and mw.sync_seen is True
        assert "can_auto_sync" not in mw.__dict__

        # the helper cannot start: Anki is NOT closed and nothing is pending
        mw, bridge = world()
        FakePopen.fail = OSError("no /bin/sh")
        message = raises("internal", bridge.restartAnki)
        assert "Anki was not closed" in message
        assert FakeTimer.calls == [] and mw.closed == 0
        assert getattr(bridge, "_plusRestart", None) is None
    finally:
        unworld()


run("1  registration: list, docs, recipe, plusInfo.instance", test1_registration)
run("2  relaunch target: outermost .app, bundle id, open argv", test2_relaunch_target)
run("3  real helper script: waits, launches, gives up", test3_helper_script)
run("4  params and errors", test4_params_and_errors)
run("5  dryRun: shape, nothing done, reopenSyncs", test5_dry_run)
run("6  scheduled: argv, timers, close, shadow, abandon, failure", test6_scheduled)

unworld()
shutil.rmtree(SCRATCH, ignore_errors=True)

print("\n===== SUMMARY =====")
n_pass = sum(1 for _, ok, _ in RESULTS if ok)
for name, ok, _ in RESULTS:
    print("%s  %s" % ("PASS" if ok else "FAIL", name))
print("%d/%d passed" % (n_pass, len(RESULTS)))
sys.exit(0 if n_pass == len(RESULTS) else 1)
