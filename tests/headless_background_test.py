# Headless verification for SPEC 3.1 revision 22 — background reads.
#
# Read-only requests (connect_plus.BACKGROUND_ACTIONS, or a multi made only of
# them) run on Anki's collection worker thread through the REAL
# aqt.taskman.TaskManager; everything that can write stays on the main thread.
#
#   1. runs_in_background: the allowlist and the multi rule (all sub-actions
#      must qualify; empty, mixed, nested and malformed multis do not).
#   2. Every allowlisted name is a real api action; cardsInfo and
#      deckNamesAndIds stay off the list (render hooks / decks.id creates).
#   3. handleInBackground declines when the setting is off, no collection is
#      open, a sync job reads 'syncing', or the request can write.
#   4. End to end over a real socket: a read runs on the worker thread while
#      the main loop keeps ticking, a write runs on the main thread, replies
#      are byte-identical with the setting on and off, multi works.
#   5. The sync guard still answers on the main thread while syncing.
#   6. A client that hangs up before its background reply is dropped quietly.

import importlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import types
import weakref

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = tempfile.mkdtemp(prefix="ancp_bg_")
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), \
    "scratch dir must not be under ~/Library"
assert "Anki2" not in SCRATCH
sys.dont_write_bytecode = True

import anki.lang  # noqa: E402

anki.lang.set_lang("en")
from anki.collection import Collection  # noqa: E402
from aqt.qt import QCoreApplication  # noqa: E402
from aqt.taskman import TaskManager  # noqa: E402

APP = QCoreApplication.instance() or QCoreApplication([])
MAIN = threading.main_thread()
PKG = "ancp_bg_pkg"
SETTINGS = {"agentLog": False}  # keep the SPEC 36.7 audit log out of the repo's user_files


def load_package():
    """The real AnkiConnect, its entry block cut (no socket, no QTimer)."""
    path = os.path.join(REPO, "connect_plus", "__init__.py")
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(REPO, "connect_plus")]
    pkg.__package__ = PKG
    sys.modules[PKG] = pkg
    util_mod = importlib.import_module(PKG + ".util")
    util_mod.setting = lambda key: SETTINGS.get(key, util_mod.DEFAULT_CONFIG[key])
    with open(path, encoding="utf-8") as handle:
        src = handle.read()
    marker = 'if __name__ != "plugin":'
    assert marker in src, "entry-block guard moved; this loader must be updated"
    pkg.__dict__["__file__"] = path
    exec(compile(src[:src.index(marker)], path, "exec"), pkg.__dict__)
    return pkg


pkg = load_package()
web = sys.modules[PKG + ".web"]
pcore = sys.modules[PKG + ".core"]

col = Collection(os.path.join(SCRATCH, "bg.anki2"))
basic = col.models.by_name("Basic")
for i in range(60):
    note = col.new_note(basic)
    note["Front"] = "made-up front %d" % i
    note["Back"] = "made-up back %d" % i
    note.tags = ["#Test::Bank::%d" % (i % 7), "#Test::Other"]
    col.add_note(note, col.decks.id("BG test"))


class FakeMw:
    """Just what TaskManager and AnkiConnect read from aqt.mw."""

    def __init__(self):
        self.col = col
        self.pm = types.SimpleNamespace(name="User 1")
        self.taskman = TaskManager(self)

    def weakref(self):
        return weakref.proxy(self)

    def requireReset(self, *args, **kwargs):
        pass


mw = FakeMw()


def make_instance():
    inst = pkg.AnkiConnect.__new__(pkg.AnkiConnect)
    inst.log = None
    inst.logLock = threading.Lock()
    inst.timer = None
    inst.window = lambda: mw
    return inst


def as_action(inst, fn):
    """fn bound to inst as an api action (the dispatcher only sees bound methods)."""
    fn.api, fn.versions = True, ()
    return types.MethodType(fn, inst)


RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append((name, True, ""))
        print("PASS  %s" % name)
    except Exception:
        RESULTS.append((name, False, traceback.format_exc()))
        print("FAIL  %s" % name)
        traceback.print_exc()


# ------------------------------------------------------------- the rules
def test1_allowlist_rule():
    rib = pkg.runs_in_background
    assert rib({"action": "findNotes", "params": {"query": "x"}})
    assert rib({"action": "notesInfo"})
    assert not rib({"action": "addNote"})
    assert not rib({"action": "cardsInfo"})
    assert not rib({"action": "deckNamesAndIds"})
    assert not rib({})
    reads = {"action": "multi", "params": {"actions": [
        {"action": "findCards", "params": {"query": "a"}},
        {"action": "findNotes", "params": {"query": "b"}}]}}
    assert rib(reads)
    mixed = {"action": "multi", "params": {"actions": [
        {"action": "findCards"}, {"action": "addTags"}]}}
    assert not rib(mixed)
    assert not rib({"action": "multi", "params": {"actions": []}})
    assert not rib({"action": "multi", "params": {"actions": "findCards"}})
    assert not rib({"action": "multi", "params": None})
    assert not rib({"action": "multi", "params": {"actions": [reads]}}), \
        "a nested multi is not itself on the list"
    assert not rib({"action": "multi", "params": {"actions": ["findCards"]}})


def test2_allowlist_names_are_real_reads():
    api = {name for name in dir(pkg.AnkiConnect)
           if getattr(getattr(pkg.AnkiConnect, name, None), "api", False)}
    missing = pkg.BACKGROUND_ACTIONS - api
    assert not missing, "not api actions: %r" % sorted(missing)
    plus_ones = pkg.BACKGROUND_ACTIONS & set(pcore.PLUS_ACTIONS)
    assert plus_ones == {"notesSlim", "checkDeckIntegrity",
                         "filteredDeckReport", "mediaExists",
                         # doctor (rev 24, SPEC 37)
                         "collectionOverview", "collectionDoctor",
                         "leechReport", "workloadForecast"}, plus_ones
    for excluded in ("cardsInfo", "deckNamesAndIds", "multi", "syncStatus",
                     "firstAidStatus", "firstAidFind", "plusInfo"):
        assert excluded not in pkg.BACKGROUND_ACTIONS, excluded


def test3_declines():
    inst = make_instance()
    taken = []

    def offer(request):
        return inst.handleInBackground(request, taken.append)

    read = {"action": "findNotes", "version": 6, "params": {"query": "deck:*"}}
    SETTINGS["webBackgroundReads"] = False
    assert offer(read) is False
    SETTINGS.pop("webBackgroundReads")
    assert offer({"action": "addTags", "version": 6}) is False
    mw.col = None
    try:
        assert offer(read) is False
    finally:
        mw.col = col
    inst._plusSyncJobState = {"state": "syncing", "startedMs": int(time.time() * 1000)}
    try:
        assert offer(read) is False
    finally:
        del inst._plusSyncJobState
    assert taken == [], "a declined request must never reach finish()"
    # and an accepted one does, on the main thread
    assert offer(read) is True
    pump_until(lambda: taken, 10)
    reply = json.loads(taken[0])
    assert reply["error"] is None and len(reply["result"]) == 60, reply


# ------------------------------------------------------- the real server
class Server:
    """A real web.WebServer on an ephemeral port, pumped by this thread."""

    def __init__(self, inst):
        SETTINGS["webBindPort"] = 0
        self.server = web.WebServer(inst.handler, inst.handleInBackground)
        self.server.listen()
        self.port = self.server.sock.getsockname()[1]

    def close(self):
        self.server.close()
        SETTINGS.pop("webBindPort", None)


def pump_until(cond, secs, server=None, gaps=None):
    """The main loop: Qt events (taskman's on_done) plus the server's tick."""
    deadline = time.time() + secs
    last = time.time()
    while not cond():
        if time.time() > deadline:
            raise AssertionError("timed out waiting on the main loop")
        APP.processEvents()
        if server is not None:
            server.server.advance()
        time.sleep(0.002)
        now = time.time()
        if gaps is not None:
            gaps.append(now - last)
        last = now


def post(port, payload, out, key):
    body = json.dumps(payload).encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n"
                  % len(body) + body)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    out[key] = data


def request(server, payload, gaps=None):
    out = {}
    t = threading.Thread(target=post, args=(server.port, payload, out, "r"))
    t.start()
    pump_until(lambda: not t.is_alive(), 30, server, gaps)
    head, body = out["r"].split(b"\r\n\r\n", 1)
    assert head.startswith(b"HTTP/1.1 200 OK"), head
    return body


def test4_end_to_end():
    inst = make_instance()
    server = Server(inst)
    seen = {}
    real_find, real_tags = inst.findNotes, inst.addTags

    def slow_find(self, query=None):
        seen["find"] = threading.current_thread()
        time.sleep(0.6)  # a long search; sleeping releases the GIL like the backend
        return real_find(query)

    def spy_tags(self, notes, tags, add=True):
        seen["tags"] = threading.current_thread()
        return real_tags(notes, tags, add)

    inst.findNotes, inst.addTags = as_action(inst, slow_find), as_action(inst, spy_tags)
    try:
        gaps = []
        t0 = time.time()
        body = request(server, {"action": "findNotes", "version": 6,
                                "params": {"query": "tag:#Test::Bank::3"}}, gaps)
        took = time.time() - t0
        reply = json.loads(body)
        assert reply["error"] is None, reply
        assert sorted(reply["result"]) == sorted(col.find_notes("tag:#Test::Bank::3")), reply
        assert seen["find"] is not MAIN, "the read ran on the main thread"
        assert took >= 0.6, took
        assert max(gaps) < 0.25, "main loop stalled %.0f ms" % (max(gaps) * 1000)

        nids = list(col.find_notes("tag:#Test::Bank::1"))
        body = request(server, {"action": "addTags", "version": 6,
                                "params": {"notes": nids, "tags": "bgwrite"}})
        assert json.loads(body)["error"] is None, body
        assert seen["tags"] is MAIN, "a write left the main thread"
        assert len(col.find_notes("tag:bgwrite")) == len(nids)

        inst.findNotes = real_find
        payload = {"action": "multi", "version": 6, "params": {"actions": [
            {"action": "findNotes", "params": {"query": "tag:bgwrite"}},
            {"action": "findCards", "params": {"query": "deck:\"BG test\""}},
            {"action": "getTags"}]}}
        on = request(server, payload)
        SETTINGS["webBackgroundReads"] = False
        try:
            off = request(server, payload)
        finally:
            SETTINGS.pop("webBackgroundReads")
        assert on == off, "background and main-thread replies differ"
        subs = json.loads(on)["result"]
        # multi success sub-responses are bare results (SPEC 25.1)
        assert len(subs[0]) == len(nids) and len(subs[1]) == 60, subs
    finally:
        inst.findNotes, inst.addTags = real_find, real_tags
        server.close()


def test5_sync_guard_on_main():
    inst = make_instance()
    server = Server(inst)
    inst._plusSyncJobState = {"state": "syncing", "startedMs": int(time.time() * 1000)}
    try:
        body = request(server, {"action": "notesSlim", "version": 6,
                                "params": {"query": "deck:*"}})
        reply = json.loads(body)
        assert reply["errorCode"] == "sync_in_progress", reply
    finally:
        del inst._plusSyncJobState
        server.close()


def test6_hangup_while_pending():
    inst = make_instance()
    server = Server(inst)
    real_find = inst.findNotes
    started = threading.Event()

    def slow_find(self, query=None):
        started.set()
        time.sleep(0.4)
        return real_find(query)

    inst.findNotes = as_action(inst, slow_find)
    try:
        body = json.dumps({"action": "findNotes", "version": 6,
                           "params": {"query": "deck:*"}}).encode()
        s = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        s.sendall(b"POST / HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        pump_until(started.is_set, 10, server)
        s.close()
        server.server.close()  # Anki quitting with the reply still pending
        done = time.time() + 1.0
        pump_until(lambda: time.time() > done, 5)  # the late on_done must not raise
        assert server.server.clients == []
        # and a fresh server still answers
        server2 = Server(inst)
        inst.findNotes = real_find
        reply = json.loads(request(server2, {"action": "findNotes", "version": 6,
                                             "params": {"query": "deck:*"}}))
        assert len(reply["result"]) == 60, reply
        server2.close()
    finally:
        inst.findNotes = real_find


run("1  runs_in_background: allowlist + multi rule", test1_allowlist_rule)
run("2  allowlist names are real api reads; exclusions hold", test2_allowlist_names_are_real_reads)
run("3  handleInBackground declines: setting, no col, syncing, writes", test3_declines)
run("4  end to end: read on worker, write on main, main loop free, identical bytes", test4_end_to_end)
run("5  sync guard still answers on the main thread", test5_sync_guard_on_main)
run("6  hang-up while a background reply is pending", test6_hangup_while_pending)

col.close()
shutil.rmtree(SCRATCH, ignore_errors=True)
print("\n===== SUMMARY =====")
n_pass = sum(1 for _, ok, _ in RESULTS if ok)
for name, ok, _ in RESULTS:
    print("%s  %s" % ("PASS" if ok else "FAIL", name))
print("%d/%d passed" % (n_pass, len(RESULTS)))
sys.exit(0 if n_pass == len(RESULTS) else 1)
