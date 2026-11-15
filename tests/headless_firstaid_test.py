# Headless verification for SPEC 34 (spec revision 21, v1.6.0): First Aid
# pages from the user's own PDF — firstAidStatus, firstAidPick,
# firstAidFind, firstAidPage (ported from UBridge's firstaid.py).
#
# Run with: <anki-venv>/bin/python headless_firstaid_test.py
#
# NO FIRST AID TEXT ANYWHERE: every PDF here is built in code from made-up
# words ("Imaginary nephritis", "Pretend nephroma"...), in a scratch dir.
# The real QtPdf (PyQt6.QtPdf, shipped with Anki's Qt 6) reads and draws
# them; no QApplication is needed for either. The file dialog is faked (no
# display); everything else runs for real through the plus.py wrappers.
# A process-wide socket deny-guard proves nothing touches the network.
#
#   1. firstaid.py loads standalone: no aqt, no Qt at import, no network
#      modules in its source; pure helpers (topic_of, printed, no_text, ...)
#   2. indexing a made-up PDF: pages, printed labels, the saved index, the
#      index reused next time, re-read when the file changes
#   3. problems: scan, password (a real RC4-encrypted PDF), broken, missing,
#      unavailable
#   4. finding pages: in-order matching beats the earlier flowchart mention,
#      ::Extra, #FirstAid as the first level, non-topics -> null
#   5. firstAidStatus / firstAidPick through the wrappers: exact shapes,
#      file name only, cancel, saved keys kept, dialog re-entrancy refused,
#      no dialog when QtPdf is unavailable
#   6. firstAidFind through the wrapper: validation, not-ready {}, 100-tag
#      ceiling, collection_unavailable, exact shape
#   7. firstAidPage through the wrapper: PNG 1400 px, label, range errors,
#      highlight, not_found / unsupported_format, starts no indexing
#   8. lockstep: registries, plusInfo docs, config key, recipe, docs

import _suite_expected as EXPECTED
import base64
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
CORE_PATH = os.path.join(REPO, "connect_plus", "core.py")
FIRSTAID_PATH = os.path.join(REPO, "connect_plus", "firstaid.py")
PKG = "ancp_firstaid_pkg"

SCRATCH = (os.environ.get("ANCP_TEST_SCRATCH")
           or tempfile.mkdtemp(prefix="ancp_test_firstaid_"))
assert not SCRATCH.startswith(os.path.expanduser("~/Library")), \
    "scratch dir must not be under ~/Library"
assert "Anki2" not in SCRATCH
if os.path.exists(SCRATCH):
    shutil.rmtree(SCRATCH)
os.makedirs(SCRATCH)
sys.dont_write_bytecode = True

# ---------------------------------------------------------------- net guard
NETWORK_ATTEMPTS = []


def _make_deny(name):
    def _deny(*args, **kwargs):
        NETWORK_ATTEMPTS.append((name, args[:2]))
        raise RuntimeError("network access blocked by headless_firstaid_test (%s)" % name)
    return _deny


socket.socket.connect = _make_deny("socket.connect")
socket.socket.connect_ex = _make_deny("socket.connect_ex")
socket.create_connection = _make_deny("socket.create_connection")
socket.getaddrinfo = _make_deny("socket.getaddrinfo")

# ---------------------------------------------------------------- loads
spec = importlib.util.spec_from_file_location("core", CORE_PATH)
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)
spec = importlib.util.spec_from_file_location("firstaid", FIRSTAID_PATH)
fa_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fa_mod)
assert "aqt" not in sys.modules, "core.py/firstaid.py pulled in aqt"
assert not any(m.startswith("PyQt6") for m in sys.modules), \
    "firstaid.py must import Qt only inside the functions that read the PDF"

import anki.lang  # noqa: E402
anki.lang.set_lang("en_US")
from anki.collection import Collection  # noqa: E402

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


def code_of(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return getattr(e, "code", None) or str(e)
    raise AssertionError("expected an error")


def error_of(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("expected an error")


# ============================================================================
# made-up PDFs (Helvetica, WinAnsi; optionally RC4-encrypted, Standard
# security handler revision 2, so QtPdf really asks for a password)
# ============================================================================
_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")


def _rc4(key, data):
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def make_pdf(path, pages, user_password=None):
    """pages: [[(x, y, size, text)], ...] on 612x792 pages; a page given as
    the string 'box' is a drawn rectangle with no text (a scan's stand-in)."""
    objs = []

    def add(body):
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    contents = []
    for lines in pages:
        if lines == "box":
            stream = b"0.5 g 72 72 468 648 re f"
        else:
            ops = []
            for x, y, size, text in lines:
                esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                ops.append("BT /F1 %d Tf %d %d Td (%s) Tj ET" % (size, x, y, esc))
            stream = "\n".join(ops).encode("latin-1")
        contents.append(add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
    pages_id = len(objs) + len(pages) + 1
    kids = [add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources "
                b"<< /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (pages_id, font, c))
            for c in contents]
    assert add(b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids)
               + b"] /Count %d >>" % len(kids)) == pages_id
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    file_id = hashlib.md5(path.encode("utf-8")).digest()
    encrypt = None
    if user_password is not None:
        p = -44
        owner = _rc4(hashlib.md5((b"owner-" + user_password + _PAD)[:32]).digest()[:5],
                     (user_password + _PAD)[:32])
        key = hashlib.md5((user_password + _PAD)[:32] + owner
                          + p.to_bytes(4, "little", signed=True) + file_id).digest()[:5]
        user = _rc4(key, _PAD)
        encrypt = add(b"<< /Filter /Standard /V 1 /R 2 /O <" + owner.hex().encode() + b"> /U <"
                      + user.hex().encode() + b"> /P %d >>" % p)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    trailer = b"<< /Size %d /Root %d 0 R /ID [<%s><%s>]" % (
        len(objs) + 1, catalog, file_id.hex().encode(), file_id.hex().encode())
    if encrypt:
        trailer += b" /Encrypt %d 0 R" % encrypt
    out += b"trailer\n" + trailer + b" >>\nstartxref\n%d\n%%%%EOF\n" % xref
    with open(path, "wb") as f:
        f.write(out)


FILLER = ["lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod",
          "tempor incididunt ut labore et dolore magna aliqua ut enim ad minim",
          "veniam quis nostrud exercitation ullamco laboris nisi ut aliquip ex ea",
          "commodo consequat duis aute irure dolor in reprehenderit in voluptate",
          "velit esse cillum dolore eu fugiat nulla pariatur excepteur sint occaecat",
          "cupidatat non proident sunt in culpa qui officia deserunt mollit anim"]


def content_page(printed, header, heading=None, mention=None):
    lines = [(50, 750, 9, "%d  %s  SECTION III  %s" % (printed, header, header.split("-")[0]))]
    y = 700
    if heading:
        lines.append((50, y, 14, heading))
        y -= 22
    for k, text in enumerate(FILLER):
        if mention and k == 2:
            text = "the made-up flowchart leads to %s when the pretend scan is odd" % mention
        lines.append((50, y, 10, text))
        y -= 14
    return lines


RENAL = "RENAL-PATHOLOGY"
CARDIO = "CARDIO-PHARMACOLOGY"
# index (0-based) -> printed number: two front pages, then 1, 2, 3...
BOOK = [
    [(150, 600, 24, "Made-up Review Book")],                        # 0: cover
    [(50, 700, 10, "Contents 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25"),
     (50, 680, 10, "Imaginary nephritis 31 32 Pretend nephroma 33 34 35 36 37 38"),
     (50, 660, 10, "Fictional cystic kidney 41 42 43 44 45 46 47 48 49 50 51")],  # 1: contents
    content_page(1, RENAL),                                         # 2 (p.1)
    content_page(2, RENAL, mention="fictional cystic kidney"),      # 3 (p.2) flowchart
    content_page(3, RENAL),                                         # 4 (p.3)
    content_page(4, RENAL, heading="Imaginary nephritis"),          # 5 (p.4)
    content_page(5, RENAL, heading="Pretend nephroma"),             # 6 (p.5)
    content_page(6, RENAL),                                         # 7 (p.6)
    content_page(7, RENAL, heading="Fictional cystic kidney"),      # 8 (p.7)
    content_page(8, CARDIO, heading="Invented blocker"),            # 9 (p.8)
    content_page(9, CARDIO),                                        # 10 (p.9)
    content_page(10, CARDIO),                                       # 11 (p.10)
]
ROOT = "#AK_Step1_v12::#FirstAid::14_Renal::04_Pathology::"
TAG_A = ROOT + "01_Imaginary_nephritis"
TAG_B = ROOT + "02_Pretend_nephroma"
TAG_C = ROOT + "03_Fictional_cystic_kidney"
TAG_D = "#AK_Step1_v12::#FirstAid::09_Cardio::05_Pharmacology::01_Invented_blocker"

PDF_DIR = os.path.join(SCRATCH, "pdfs")
os.makedirs(PDF_DIR)
GOOD = os.path.join(PDF_DIR, "Made-up Review Book.pdf")
SCAN_PDF = os.path.join(PDF_DIR, "scanned.pdf")
LOCKED = os.path.join(PDF_DIR, "locked.pdf")
BROKEN = os.path.join(PDF_DIR, "broken.pdf")
make_pdf(GOOD, BOOK)
make_pdf(SCAN_PDF, ["box"] * 6)
make_pdf(LOCKED, BOOK[:4], user_password=b"made-up-password")
with open(BROKEN, "wb") as f:
    f.write(b"%PDF-1.4\nthis is not really a pdf at all\n" * 20)


def wait(fa, secs=20):
    assert fa.finished.wait(secs), "indexing did not finish"
    return fa


def new_index(name):
    return os.path.join(SCRATCH, "user_files_" + name, "first_aid_index.json")


# ============================================================================
# 1 — standalone purity + pure helpers
# ============================================================================
def test1_pure_helpers():
    src = open(FIRSTAID_PATH, encoding="utf-8").read()
    imports = [line.split()[1] for line in src.splitlines()
               if line.strip().startswith(("import ", "from "))]
    allowed = {"json", "os", "re", "threading", "unicodedata", "bisect", "collections",
               "difflib", "functools", "PyQt6.QtPdf", "PyQt6.QtCore", "PyQt6.QtGui"}
    assert set(imports) <= allowed, sorted(set(imports) - allowed)
    for word in ("socket", "urllib", "http", "requests", "QNetwork", "aqt", "anki."):
        assert word not in set(imports), word
    assert "QtNetwork" not in src and "QUrl" not in src
    assert fa_mod.WIDTH == 1400 and fa_mod.NEAR == 12
    assert fa_mod.PROBLEMS == ("missing", "scan", "password", "unavailable")

    t = fa_mod.topic_of
    assert t(TAG_A) == ["Renal", "Pathology", "Imaginary nephritis"], t(TAG_A)
    assert t(TAG_A + "::Extra") == t(TAG_A)
    assert t(TAG_A + "::extra::*") == t(TAG_A)
    assert t("#FirstAid::14_Renal::04_Pathology::02_Pretend_nephroma") == \
        ["Renal", "Pathology", "Pretend nephroma"]
    assert t("#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video") is None
    assert t("#AK_Step1_v12::#FirstAid::14_Renal") is None
    assert t("#AK_Step1_v12::#FirstAid::14_Renal::^Not_a_topic") is None
    assert t("#AK_Step1_v12::#FirstAid::14_Renal::Retired_stuff::01_Old") is None
    assert t("#AK_Step1_v12::#FirstAid::14_Renal::FA-Cardio") is None
    assert t("") is None and t("::") is None

    assert fa_mod.words("Ménière  α1-Thing") == "meniere a 1 thing", fa_mod.words("Ménière  α1-Thing")
    assert fa_mod.names_of("Pretend Thing (Other Name)") == \
        ["pretend thing other name", "pretend thing", "other name"]
    assert fa_mod.heading_span("intro text\nImaginary  nephritis is here", "Imaginary nephritis") == (11, 31)
    assert fa_mod.headings_of(["Renal", "Pathology", "Imaginary nephritis"]) == ["imaginary nephritis"]
    assert fa_mod.no_text(["", "x" * 50]) is True
    assert fa_mod.no_text(["x" * 250, ""]) is False
    # a PDF whose own labels just count from 1: the running header's number
    pages = ["cover", "contents"] + ["%d renal pathology %s" % (n, "w " * 120) for n in range(1, 9)]
    labels = fa_mod.printed([str(i + 1) for i in range(len(pages))], pages)
    assert labels[2:] == [str(n) for n in range(1, 9)], labels
    assert fa_mod.printed(["i", "ii", "1"], ["a", "b", "c"]) == ["i", "ii", "1"]  # the PDF says


# ============================================================================
# 2 — indexing a made-up PDF: pages, labels, the saved index, reuse, re-read
# ============================================================================
def test2_index_save_reuse_reread():
    cache = new_index("t2")
    fa_mod._current = None
    fa = wait(fa_mod.current(GOOD, cache))
    assert fa.ready and not fa.problem, fa.problem
    assert fa.total == len(BOOK) == len(fa.pages)
    assert fa.progress == 1.0
    assert fa.labels[:2] == ["1", "2"] and fa.labels[2:] == [str(n) for n in range(1, 11)], fa.labels
    assert "imaginary nephritis" in fa.pages[5]
    # the saved index: key + each page's words + labels, in user_files
    with open(cache, encoding="utf-8") as f:
        saved = json.load(f)
    assert set(saved) == {"key", "pages", "labels"}, sorted(saved)
    assert saved["pages"] == fa.pages and saved["labels"] == fa.labels
    assert saved["key"].startswith(fa_mod.INDEX_VERSION + "|")
    assert not [n for n in os.listdir(os.path.dirname(cache)) if n.endswith(".tmp")]
    # the same file again: the index is reused, the PDF not even opened
    fa_mod._current = None
    real_open = fa_mod._open
    fa_mod._open = lambda path: (_ for _ in ()).throw(AssertionError("PDF re-read"))
    try:
        again = wait(fa_mod.current(GOOD, cache))
        assert again is not fa and again.ready and again.pages == fa.pages
        assert fa_mod.current(GOOD, cache) is again  # one at a time, kept
    finally:
        fa_mod._open = real_open
    # the file changes: read again, not served stale
    copy = os.path.join(PDF_DIR, "changing.pdf")
    make_pdf(copy, BOOK[:6])
    first = wait(fa_mod.current(copy, cache))
    assert first.total == 6
    make_pdf(copy, BOOK)
    os.utime(copy, (time.time() + 5, time.time() + 5))
    second = wait(fa_mod.current(copy, cache))
    assert second is not first and second.total == len(BOOK)


# ============================================================================
# 3 — problems: scan, password, broken, missing, unavailable
# ============================================================================
def test3_problems():
    cache = new_index("t3")
    for path, problem in ((SCAN_PDF, "scan"), (LOCKED, "password"), (BROKEN, "scan")):
        fa_mod._current = None
        fa = wait(fa_mod.current(path, cache))
        assert fa.problem == problem, (path, fa.problem)
        assert not fa.ready
        status = fa_mod.status_of(path, fa)
        assert status["problem"] == problem and status["ready"] is False, status
        assert status["file"] == os.path.basename(path)
    assert not os.path.exists(cache), "a failed PDF must not leave an index"
    # missing: chosen, not there
    gone = os.path.join(PDF_DIR, "gone.pdf")
    assert fa_mod.current(gone, cache) is None
    assert fa_mod.status_of(gone, None) == {"file": "gone.pdf", "pageCount": 0, "ready": False,
                                            "progress": 0.0, "problem": "missing"}
    # nothing chosen
    assert fa_mod.status_of("", None) == {"file": None, "pageCount": 0, "ready": False,
                                          "progress": 0.0, "problem": None}
    # unavailable: this Qt has no PDF reader -> said even with nothing chosen
    real_pdf = fa_mod._pdf
    fa_mod._pdf = lambda: None
    try:
        assert fa_mod.current(GOOD, cache) is None
        assert fa_mod.status_of("", None)["problem"] == "unavailable"
        assert fa_mod.status_of(GOOD, None)["problem"] == "unavailable"
        err = error_of(lambda: fa_mod._open(GOOD))
        assert getattr(err, "problem", None) == "unavailable", err
    finally:
        fa_mod._pdf = real_pdf


# ============================================================================
# 4 — finding pages
# ============================================================================
def test4_find_in_order():
    cache = new_index("t4")
    fa_mod._current = None
    fa = wait(fa_mod.current(GOOD, cache))
    deck_tags = [TAG_A, TAG_B, TAG_C, TAG_D, "#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video"]
    reads = []

    def all_tags():
        reads.append(1)
        return deck_tags

    pages = fa.pages_for([TAG_A, TAG_B, TAG_C, TAG_D], all_tags)
    assert pages == {TAG_A: {"page": 5, "label": "4"}, TAG_B: {"page": 6, "label": "5"},
                     TAG_C: {"page": 8, "label": "7"}, TAG_D: {"page": 9, "label": "8"}}, pages
    # the collection's tags are read once per PDF, not per call
    fa.pages_for([TAG_C], all_tags)
    assert len(reads) == 1, reads
    # ::Extra, #FirstAid first, not-a-topic and nowhere-in-the-book tags
    more = fa.pages_for([TAG_C + "::Extra", "#FirstAid::14_Renal::04_Pathology::02_Pretend_nephroma",
                         "#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video",
                         ROOT + "09_Nowhere_in_this_book", ""], all_tags)
    assert more[TAG_C + "::Extra"] == {"page": 8, "label": "7"}, more
    assert more["#FirstAid::14_Renal::04_Pathology::02_Pretend_nephroma"]["page"] == 6
    assert more["#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video"] is None
    assert more[ROOT + "09_Nowhere_in_this_book"] is None
    assert more[""] is None
    # WHY the order matters: without the section's other topics, the earlier
    # flowchart page (3) that only mentions it ties and wins
    plain = fa_mod.FirstAid(GOOD, cache)
    plain.start()
    wait(plain)
    plain.order([])
    assert plain.find(["Renal", "Pathology", "Fictional cystic kidney"]) == 3
    assert fa.find(["Renal", "Pathology", "Fictional cystic kidney"]) == 8
    # the contents page (mostly page numbers) never counts
    assert all(p["page"] != 1 for p in pages.values())
    # not ready: {}
    fresh = fa_mod.FirstAid(GOOD, cache)
    assert fresh.pages_for([TAG_A], all_tags) == {}


# ============================================================================
# the wrapper world: plus.py under a private package, a fake addonManager
# (Anki's semantics: shipped config.json under the user's saved keys), a
# fake file dialog, a scratch collection with made-up First Aid tags
# ============================================================================
def load_plus():
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [os.path.join(REPO, "connect_plus")]
        pkg.__package__ = PKG
        sys.modules[PKG] = pkg
    return importlib.import_module(PKG + ".plus")


plus = load_plus()
util_mod = sys.modules[PKG + ".util"]
pfa = sys.modules[PKG + ".firstaid"]
pcore = sys.modules[PKG + ".core"]
import aqt.qt  # noqa: E402  (plus.py imports QFileDialog from here at call time)

with open(os.path.join(REPO, "connect_plus", "config.json"), encoding="utf-8") as fh:
    SHIPPED = json.load(fh)


class FakeManager:
    def __init__(self):
        self.meta = {}
        self.writes = []

    def addonFromModule(self, module):
        return module.split(".")[0]

    def addonMeta(self, addon):
        return json.loads(json.dumps(self.meta))

    def getConfig(self, module):
        merged = dict(SHIPPED)
        merged.update(self.meta.get("config", {}))
        return merged

    def writeConfig(self, module, conf):
        self.writes.append(json.loads(json.dumps(conf)))
        self.meta["config"] = json.loads(json.dumps(conf))


class FakeMw:
    def __init__(self, manager):
        self.addonManager = manager
        self.raised = 0

    def raise_(self):
        self.raised += 1

    def activateWindow(self):
        pass


class FakeDialog:
    answers = []
    calls = []
    inside = None  # a callable run while the dialog is "open"

    @classmethod
    def getOpenFileName(cls, parent, title, start, filters):
        cls.calls.append((parent, title, start, filters))
        if cls.inside is not None:
            cls.inside()
        return (cls.answers.pop(0), "PDF (*.pdf)")


col = Collection(os.path.join(SCRATCH, "firstaid.anki2"))
for tag in (TAG_A, TAG_B, TAG_C, TAG_D):
    note = col.new_note(col.models.by_name("Basic"))
    note["Front"] = "made-up card for " + tag.rsplit("::", 1)[-1]
    note.tags = [tag]
    col.add_note(note, col.decks.id("FA test"))


class Bridge(plus.PlusMixin):
    index_path = new_index("wrapper")
    collection_ok = True

    def collection(self):
        if not self.collection_ok:
            raise Exception("collection is not available")
        return col

    def _plusFirstAidIndexPath(self):
        return self.index_path


def world():
    """A fresh install: nothing chosen, nothing indexed."""
    manager = FakeManager()
    util_mod.aqt = types.SimpleNamespace(mw=FakeMw(manager))
    pfa._current = None
    FakeDialog.answers, FakeDialog.calls, FakeDialog.inside = [], [], None
    Bridge.index_path = new_index("wrapper_%d" % time.time_ns())
    Bridge.collection_ok = True
    return manager, Bridge()


REAL_AQT = util_mod.aqt
REAL_DIALOG = aqt.qt.QFileDialog
aqt.qt.QFileDialog = FakeDialog
STATUS_KEYS = {"file", "pageCount", "ready", "progress", "problem"}


def ready_status(bridge, secs=20):
    deadline = time.time() + secs
    while time.time() < deadline:
        status = bridge.firstAidStatus()
        if status["ready"] or status["problem"]:
            return status
        time.sleep(0.02)
    raise AssertionError("never ready: %r" % status)


# ============================================================================
# 5 — firstAidStatus / firstAidPick through the wrappers
# ============================================================================
def test5_status_and_pick():
    manager, bridge = world()
    manager.meta["config"] = {"suspendNewCards": True}  # a key the user saved before
    assert bridge.firstAidStatus() == {"file": None, "pageCount": 0, "ready": False,
                                       "progress": 0.0, "problem": None}
    # cancel: nothing written
    FakeDialog.answers = [""]
    assert bridge.firstAidPick() == {"cancelled": True}
    assert manager.writes == [] and util_mod.aqt.mw.raised == 1
    parent, title, start, filters = FakeDialog.calls[0]
    assert title == core.FIRST_AID_DIALOG_TITLE and filters == "PDF (*.pdf)"
    assert start == os.path.expanduser("~")
    # choose the made-up book
    FakeDialog.answers = [GOOD]
    picked = bridge.firstAidPick()
    assert set(picked) == STATUS_KEYS, picked
    assert picked["file"] == "Made-up Review Book.pdf" and "/" not in picked["file"]
    assert picked["problem"] is None
    # the saved keys come back as saved, plus this one — nothing else added
    assert manager.meta["config"] == {"suspendNewCards": True, "first_aid_pdf": GOOD}, manager.meta
    eff = bridge.plusInfo()["effectiveConfig"]
    assert eff["preserveSuspendedOnReschedule"]["source"] == "shipped_default", eff
    assert eff["suspendNewCards"] == {"value": True, "source": "user_config"}, eff
    status = ready_status(bridge)
    assert status == {"file": "Made-up Review Book.pdf", "pageCount": len(BOOK), "ready": True,
                      "progress": 1.0, "problem": None}, status
    assert os.path.isfile(Bridge.index_path)
    # the next dialog starts at the chosen file
    FakeDialog.answers = [""]
    bridge.firstAidPick()
    assert FakeDialog.calls[-1][2] == GOOD
    # re-entrancy: a second pick while the dialog is open is refused; other
    # requests are answered meanwhile
    seen = {}

    def inside():
        seen["pick"] = code_of(lambda: bridge.firstAidPick())
        seen["status"] = bridge.firstAidStatus()

    FakeDialog.inside, FakeDialog.answers = inside, [""]
    assert bridge.firstAidPick() == {"cancelled": True}
    assert seen["pick"] == "validation_error", seen
    assert seen["status"]["ready"] is True
    FakeDialog.inside = None
    assert bridge._plusFirstAidPicking is False  # the flag never sticks
    # a problem file: saved, and the status says so
    FakeDialog.answers = [LOCKED]
    assert bridge.firstAidPick()["file"] == "locked.pdf"
    assert ready_status(bridge)["problem"] == "password"
    # missing
    manager.meta["config"]["first_aid_pdf"] = os.path.join(PDF_DIR, "moved away.pdf")
    assert bridge.firstAidStatus() == {"file": "moved away.pdf", "pageCount": 0, "ready": False,
                                       "progress": 0.0, "problem": "missing"}
    # a hand-edited non-string value reads as nothing chosen
    manager.meta["config"]["first_aid_pdf"] = 42
    assert bridge.firstAidStatus()["file"] is None
    # unavailable: no dialog at all
    real_pdf = pfa._pdf
    pfa._pdf = lambda: None
    try:
        calls = len(FakeDialog.calls)
        out = bridge.firstAidPick()
        assert out["problem"] == "unavailable" and set(out) == STATUS_KEYS, out
        assert len(FakeDialog.calls) == calls, "a dialog opened with no PDF reader"
    finally:
        pfa._pdf = real_pdf
    # no main window (Anki still starting): refused, retryable, no dialog
    real_mw = util_mod.aqt.mw
    util_mod.aqt.mw = None
    try:
        calls = len(FakeDialog.calls)
        assert code_of(lambda: bridge.firstAidPick()) == "collection_unavailable"
        assert len(FakeDialog.calls) == calls, "a dialog opened with no main window"
    finally:
        util_mod.aqt.mw = real_mw
    # the real index location: the add-on's own user_files
    plain = plus.PlusMixin()
    assert plain._plusFirstAidIndexPath() == os.path.join(
        REPO, "connect_plus", "user_files", "first_aid_index.json")
    # guarded like every collection-era action: refused mid-sync
    bridge._plusSyncJobState = {"state": "syncing", "startedMs": int(time.time() * 1000)}
    try:
        assert code_of(lambda: bridge.firstAidStatus()) == "sync_in_progress"
    finally:
        bridge._plusSyncJobState = None


# ============================================================================
# 6 — firstAidFind through the wrapper
# ============================================================================
def test6_find_wrapper():
    manager, bridge = world()
    for bad in ("not a list", None, {"t": 1}, [1], [TAG_A, None]):
        assert code_of(lambda b=bad: bridge.firstAidFind(tags=b)) == "invalid_param", bad
    assert code_of(lambda: bridge.firstAidFind()) == "invalid_param"
    err = error_of(lambda: bridge.firstAidFind(tags=[TAG_A] * 101))
    assert err.code == "invalid_param" and "at most 100" in str(err), str(err)
    # nothing chosen
    assert bridge.firstAidFind(tags=[TAG_A]) == {"ready": False, "progress": 0.0, "near": 12,
                                                 "pageCount": 0, "pages": {}}
    # chosen: the first find starts indexing too; pages {} until ready
    manager.meta["config"] = {"first_aid_pdf": GOOD}
    first = bridge.firstAidFind(tags=[TAG_A])
    assert set(first) == {"ready", "progress", "near", "pageCount", "pages"}, first
    assert pfa._current is not None, "firstAidFind did not start indexing"
    if not first["ready"]:
        assert first["pages"] == {}, first
    wait(pfa._current)
    # no collection yet (profile screen): retryable, nothing cached wrongly
    Bridge.collection_ok = False
    assert code_of(lambda: bridge.firstAidFind(tags=[TAG_C])) == "collection_unavailable"
    Bridge.collection_ok = True
    tags = [TAG_A, TAG_B, TAG_C, TAG_C + "::Extra", TAG_D,
            "#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video"]
    found = bridge.firstAidFind(tags=tags)
    assert found == {"ready": True, "progress": 1.0, "near": 12, "pageCount": len(BOOK),
                     "pages": {TAG_A: {"page": 5, "label": "4"},
                               TAG_B: {"page": 6, "label": "5"},
                               TAG_C: {"page": 8, "label": "7"},
                               TAG_C + "::Extra": {"page": 8, "label": "7"},
                               TAG_D: {"page": 9, "label": "8"},
                               "#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video": None}}, found
    assert bridge.firstAidFind(tags=[])["pages"] == {}
    assert len(bridge.firstAidFind(tags=[TAG_A] * 100)["pages"]) == 1  # 100 is fine
    json.dumps(found)  # wire-safe


# ============================================================================
# 7 — firstAidPage through the wrapper
# ============================================================================
def png_image(data):
    from PyQt6.QtGui import QImage
    img = QImage.fromData(base64.b64decode(data), "PNG")
    assert not img.isNull()
    return img


def yellow_pixels(img, box=(80, 120, 600, 260)):
    """Highlight-tinted pixels in a region (the heading's line on a page)."""
    count = 0
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            c = img.pixelColor(x, y)
            if c.red() > 230 and c.green() > 200 and c.blue() < 215:
                count += 1
    return count


def test7_page_wrapper():
    manager, bridge = world()
    for bad in ("3", 3.0, True, None, [3]):
        assert code_of(lambda b=bad: bridge.firstAidPage(page=b)) == "invalid_param", bad
    assert code_of(lambda: bridge.firstAidPage(page=1, tag=5)) == "invalid_param"
    err = error_of(lambda: bridge.firstAidPage(page=0))
    assert err.code == "not_found" and "firstAidPick" in str(err), str(err)
    manager.meta["config"] = {"first_aid_pdf": os.path.join(PDF_DIR, "elsewhere", "gone.pdf")}
    err = error_of(lambda: bridge.firstAidPage(page=0))
    assert err.code == "not_found" and "gone.pdf" in str(err) and "elsewhere" not in str(err), str(err)

    # read-only: drawing a page of an unindexed PDF starts no indexing
    manager.meta["config"] = {"first_aid_pdf": GOOD}
    early = bridge.firstAidPage(page=8)
    assert pfa._current is None and not os.path.exists(Bridge.index_path), \
        "firstAidPage started indexing"
    assert early["label"] == "9"  # the PDF's own label until the index knows better
    ready_status(bridge)  # now index it
    for bad_page in (-1, len(BOOK), 10 ** 6):
        err = error_of(lambda p=bad_page: bridge.firstAidPage(page=p))
        assert err.code == "invalid_param", (bad_page, str(err))
        assert "0-%d" % (len(BOOK) - 1) in str(err), str(err)
    plain = bridge.firstAidPage(page=8)
    assert set(plain) == {"type", "data", "page", "label", "pageCount"}, sorted(plain)
    assert plain["type"] == "image/png" and plain["page"] == 8
    assert plain["label"] == "7" and plain["pageCount"] == len(BOOK)
    raw = base64.b64decode(plain["data"])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    img = png_image(plain["data"])
    assert img.width() == 1400 and img.height() == round(792 * 1400 / 612), (img.width(), img.height())
    marked = bridge.firstAidPage(page=8, tag=TAG_C)
    assert marked["label"] == plain["label"] and marked["data"] != plain["data"]
    assert yellow_pixels(png_image(plain["data"])) == 0
    assert yellow_pixels(png_image(marked["data"])) > 500, "the heading was not highlighted"
    # a tag whose heading isn't on this page, or no topic at all: nothing marked
    other = bridge.firstAidPage(page=8, tag=TAG_D)
    assert yellow_pixels(png_image(other["data"])) == 0
    junk = bridge.firstAidPage(page=8, tag="#AK_Step1_v12::#B&B::01_Renal::02_Made_up_video")
    assert junk["data"] == plain["data"]
    # find -> page agree on the label
    hit = bridge.firstAidFind(tags=[TAG_A])["pages"][TAG_A]
    assert bridge.firstAidPage(page=hit["page"], tag=TAG_A)["label"] == hit["label"]
    # can't be drawn: password-protected, broken, no PDF reader
    for path in (LOCKED, BROKEN):
        manager.meta["config"] = {"first_aid_pdf": path}
        assert code_of(lambda: bridge.firstAidPage(page=0)) == "unsupported_format", path
    manager.meta["config"] = {"first_aid_pdf": GOOD}
    real_pdf = pfa._pdf
    pfa._pdf = lambda: None
    try:
        assert code_of(lambda: bridge.firstAidPage(page=0)) == "unsupported_format"
    finally:
        pfa._pdf = real_pdf


# ============================================================================
# 8 — lockstep: registries, plusInfo docs, config, recipe, docs
# ============================================================================
NEW = ["firstAidStatus", "firstAidPick", "firstAidFind", "firstAidPage"]


def test8_lockstep():
    assert core.PLUS_VERSION == EXPECTED.VERSION and core.PLUS_SPEC_REVISION == EXPECTED.SPEC_REVISION
    assert len(core.PLUS_ACTIONS) == EXPECTED.ACTIONS and len(set(core.PLUS_ACTIONS)) == EXPECTED.ACTIONS
    # revision 23 (SPEC 35) put restartAnki right after the First Aid actions;
    # later revisions append their blocks after it, plusInfo always last
    first = core.PLUS_ACTIONS.index(NEW[0])
    assert core.PLUS_ACTIONS[first:first + 5] == NEW + ["restartAnki"], core.PLUS_ACTIONS[first:]
    assert core.PLUS_ACTIONS[-1] == "plusInfo"
    for name in NEW:
        assert core.PLUS_ACTION_SUMMARIES[name].strip(), name
        assert core.PLUS_ACTION_RETURNS[name].strip(), name
    assert set(core.PLUS_ACTION_PRESERVES) >= {"firstAidStatus", "firstAidFind", "firstAidPick"}
    assert "firstAidPage" not in core.PLUS_ACTION_PRESERVES  # read-only, starts nothing
    assert ("%d Agent Connect actions" % EXPECTED.ACTIONS) in core.PLUS_ERROR_PREFIX_NOTE
    # config key: core constant, util default, shipped config.json agree
    assert core.FIRST_AID_CONFIG_KEY == "first_aid_pdf"
    assert util_mod.DEFAULT_CONFIG["first_aid_pdf"] == "" == SHIPPED["first_aid_pdf"]
    assert core.FIRST_AID_MAX_TAGS == 100
    # the index is never in the repo
    gitignore = open(os.path.join(REPO, ".gitignore"), encoding="utf-8").read().split()
    assert "connect_plus/user_files/" in gitignore
    assert not os.path.exists(os.path.join(REPO, "connect_plus", "user_files")), \
        "a test wrote into the repo's user_files"

    util_mod.aqt = REAL_AQT
    orig = util_mod.setting
    util_mod.setting = lambda key: util_mod.DEFAULT_CONFIG[key]
    try:
        info = Bridge().plusInfo()
    finally:
        util_mod.setting = orig
    assert info["version"] == EXPECTED.VERSION and info["specRevision"] == EXPECTED.SPEC_REVISION
    assert info["actions"] == list(core.PLUS_ACTIONS)  # order checked against core above
    docs = info["actionDocs"]
    assert docs["firstAidStatus"]["params"] == ""
    assert docs["firstAidPick"]["params"] == ""
    assert docs["firstAidFind"]["params"] == "tags"
    assert docs["firstAidPage"]["params"] == "page, tag=null"
    for name in NEW:
        assert docs[name]["summary"] == core.PLUS_ACTION_SUMMARIES[name]
    for key in ("file", "pageCount", "ready", "progress", "problem", "missing", "scan",
                "password", "unavailable"):
        assert key in docs["firstAidStatus"]["returns"], key
    for key in ("ready", "progress", "near", "pageCount", "pages", "page", "label"):
        assert key in docs["firstAidFind"]["returns"], key
    for key in ("type", "data", "page", "label", "pageCount", "image/png"):
        assert key in docs["firstAidPage"]["returns"], key
    assert "cancelled" in docs["firstAidPick"]["returns"]
    assert "preserves" in docs["firstAidPick"] and "preserves" not in docs["firstAidPage"]
    for code in ("not_found", "unsupported_format", "validation_error"):
        assert "firstAid" in info["errorCodes"][code]["meaning"], code
    recipe = next(r for r in info["recipes"] if r["name"] == "first aid pages")
    assert recipe["example"]["action"] in core.PLUS_ACTIONS
    assert all(name in recipe["description"] for name in NEW)

    readme = open(os.path.join(REPO, "README.md"), encoding="utf-8").read()
    for name in NEW:
        assert "| `%s` |" % name in readme, name
    assert ("**%d new actions**" % EXPECTED.ACTIONS) in readme
    spec_text = open(os.path.join(REPO, "SPEC.md"), encoding="utf-8").read()
    assert spec_text.startswith("# Agent Connect")
    assert "Version: %s (spec revision %d," % (EXPECTED.VERSION, EXPECTED.SPEC_REVISION) in spec_text[:4000]
    assert "## 34. First Aid pages" in spec_text
    for name in NEW + ["first_aid_pdf", "first_aid_index.json", "user_files"]:
        assert name in spec_text, name
    config_md = open(os.path.join(REPO, "connect_plus", "config.md"), encoding="utf-8").read()
    assert "first_aid_pdf" in config_md


run("1  firstaid.py standalone + pure helpers", test1_pure_helpers)
run("2  index: pages, printed labels, saved index, reuse, re-read", test2_index_save_reuse_reread)
run("3  problems: scan, password, broken, missing, unavailable", test3_problems)
run("4  find: in-order beats the flowchart, ::Extra, non-topics", test4_find_in_order)
run("5  firstAidStatus/firstAidPick wrappers", test5_status_and_pick)
run("6  firstAidFind wrapper", test6_find_wrapper)
run("7  firstAidPage wrapper: PNG, label, range, highlight", test7_page_wrapper)
run("8  lockstep: registries, plusInfo, config, recipe, docs", test8_lockstep)

aqt.qt.QFileDialog = REAL_DIALOG
util_mod.aqt = REAL_AQT
for module in (fa_mod, pfa):  # let indexing threads finish before teardown
    if module._current is not None:
        module._current.finished.wait(20)
col.close()
shutil.rmtree(SCRATCH, ignore_errors=True)

FINAL = []
if NETWORK_ATTEMPTS:
    FINAL.append("network attempts recorded: %r" % NETWORK_ATTEMPTS)
print("\n===== SUMMARY =====")
n_pass = sum(1 for _, ok, _ in RESULTS if ok)
for name, ok, _ in RESULTS:
    print("%s  %s" % ("PASS" if ok else "FAIL", name))
for problem in FINAL:
    print("FAIL  exit-gate: %s" % problem)
print("%d/%d passed; network attempts: %d" % (n_pass, len(RESULTS), len(NETWORK_ATTEMPTS)))
sys.exit(0 if (n_pass == len(RESULTS) and not FINAL) else 1)
