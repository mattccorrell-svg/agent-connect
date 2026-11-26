"""Headless verification for SPEC 39 (token budget): plusInfo detail='brief',
plusInfo actions=[...], and the tools/ac.py command line.

Run with: <anki-python> tests/headless_tokens_test.py   (see tests/run_all.py)
"""
import importlib
import io
import json
import os
import sys
import threading
import traceback
import types
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer

import _suite_expected as EXPECTED

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = "ancp_tokens_pkg"
pkg = types.ModuleType(PKG)
pkg.__path__ = [os.path.join(REPO, "connect_plus")]
sys.modules[PKG] = pkg
plus = importlib.import_module(PKG + ".plus")
core = sys.modules[PKG + ".core"]
util = sys.modules[PKG + ".util"]
util.setting = lambda key: util.DEFAULT_CONFIG[key]
sys.path.insert(0, os.path.join(REPO, "tools"))
import ac  # noqa: E402

RESULTS = []


def run(name, fn):
    try:
        fn()
        RESULTS.append((name, True))
        print("PASS  " + name)
    except Exception:
        RESULTS.append((name, False))
        print("FAIL  " + name)
        traceback.print_exc()


def tokens(obj):
    return len(json.dumps(obj)) // 4


def test1_brief_summary():
    assert core.brief_summary("One. Two.") == "One."
    assert core.brief_summary("No period here") == "No period here"
    assert core.brief_summary("a  b\n c. d") == "a b c."
    long = "x" * 300
    out = core.brief_summary(long)
    assert len(out) == core.PLUS_INFO_BRIEF_SUMMARY_MAX and out.endswith("…")
    # decimals and dotted names don't end a sentence early
    assert core.brief_summary("Rate 0.9 ok. Next") == "Rate 0.9 ok."


def test2_brief_mode():
    m = plus.PlusMixin()
    full = m.plusInfo()
    brief = m.plusInfo(detail="brief")
    assert brief["detail"] == "brief"
    assert list(brief["actions"]) == list(core.PLUS_ACTIONS)
    assert len(brief["actions"]) == EXPECTED.ACTIONS
    for name, line in brief["actions"].items():
        assert line and len(line) <= core.PLUS_INFO_BRIEF_SUMMARY_MAX, name
    assert brief["version"] == full["version"]
    assert brief["specRevision"] == full["specRevision"]
    assert brief["effectiveConfig"] == full["effectiveConfig"]
    assert brief["instance"]["pid"] == os.getpid()
    assert brief["recipes"] == [r["name"] for r in core.PLUS_RECIPES]
    assert "actionDocs" not in brief and "plusInfo" in brief["next"]
    # tools: only when the download's helper scripts sit next to the add-on
    assert "tools" not in brief, brief.get("tools")   # repo checkout: none
    import tempfile
    fake = tempfile.mkdtemp(prefix="ancp_tools_")
    saved = plus.TOOLS_DIR
    plus.TOOLS_DIR = fake
    try:
        tools = m.plusInfo(detail="brief")["tools"]
        assert tools["dir"] == fake and set(tools) == {"dir", "ac.py", "anki_sandbox.py"}
    finally:
        plus.TOOLS_DIR = saved
        os.rmdir(fake)
    # the point of the mode: a small fraction of the full payload
    assert tokens(brief) < 3500, tokens(brief)
    assert tokens(brief) * 5 < tokens(full), (tokens(brief), tokens(full))
    # default is unchanged (back compat)
    assert m.plusInfo(detail="full") == full
    assert "actionDocs" in full and "detail" not in full


def test3_actions_mode():
    m = plus.PlusMixin()
    full = m.plusInfo()
    one = m.plusInfo(actions=["createFilteredDeck"])
    assert list(one["actionDocs"]) == ["createFilteredDeck"]
    assert one["actionDocs"]["createFilteredDeck"] == \
        full["actionDocs"]["createFilteredDeck"]
    assert set(one["errorCodes"]) == set(core.PLUS_ERROR_CODES)
    assert all(set(v) == {"retryable"} for v in one["errorCodes"].values())
    names = [r["name"] for r in one["recipes"]]
    assert "safe deck export" in names, names
    # a bare string is accepted
    assert list(m.plusInfo(actions="syncNow")["actionDocs"]) == ["syncNow"]
    assert tokens(one) * 4 < tokens(full)


def test4_actions_mode_upstream_and_errors():
    class Bridge(plus.PlusMixin):
        @util.api()
        def findNotes(self, query=None):  # stands in for an upstream action
            return []
    m = Bridge()
    out = m.plusInfo(actions=["findNotes", "notesSlim"])
    assert out["upstreamActions"]["findNotes"]["params"] == "query=null"
    assert out["upstreamActions"]["findNotes"]["docs"] == core.DOCS_UPSTREAM
    assert list(out["actionDocs"]) == ["notesSlim"]
    for bad, needle in ((dict(detail="short"), "detail"),
                        (dict(actions=[]), "non-empty"),
                        (dict(actions=[3]), "non-empty"),
                        (dict(actions=["bulkAddNote"]), "bulkAddNotes")):
        try:
            m.plusInfo(**bad)
            raise AssertionError("no error for %r" % bad)
        except core.PlusError as err:
            assert str(err).startswith("[invalid_param] "), str(err)
            assert needle in str(err), str(err)
    # private helpers are not actions
    try:
        m.plusInfo(actions=["_plusInfoBrief"])
        raise AssertionError("helper leaked as an action")
    except core.PlusError:
        pass


def test5_docs_name_the_modes():
    assert "detail='brief'" in core.PLUS_ACTION_SUMMARIES["plusInfo"]
    assert "detail='brief'" in core.PLUS_ACTION_RETURNS["plusInfo"]
    params = plus.PlusMixin().plusInfo(
        actions=["plusInfo"])["actionDocs"]["plusInfo"]["params"]
    assert params == 'detail="full", actions=null', params
    with open(os.path.join(REPO, "SPEC.md"), encoding="utf-8") as fh:
        assert "## 39. Token budget" in fh.read()
    with open(os.path.join(REPO, "skills", "anki-bulk-cards", "SKILL.md"),
              encoding="utf-8") as fh:
        skill = fh.read()
    assert "detail" in skill and "brief" in skill and "tools/ac.py" in skill


def test6_ac_parsing():
    action, params, opts = ac.parse_args(
        ["notesSlim", "query=deck:X", "limit=5", "stripHtml=true",
         "noteIds=[1,2]", "--table", "notes", "--keys", "noteId,fields"])
    assert action == "notesSlim"
    assert params == {"query": "deck:X", "limit": 5, "stripHtml": True,
                      "noteIds": [1, 2]}
    assert opts["table"] == "notes" and opts["keys"] == ["noteId", "fields"]
    assert ac.parse_args(["help"])[:2] == ("plusInfo", {"detail": "brief"})
    assert ac.parse_args(["help", "a", "b"])[:2] == \
        ("plusInfo", {"actions": ["a", "b"]})
    assert ac.parse_args(["x", "--params", '{"a": 1}', "b=2"])[1] == \
        {"a": 1, "b": 2}
    assert ac.parse_args(["x", "--table", "k=v"])[2]["table"] == ""


def test7_ac_render():
    rows = {"notes": [{"id": 1, "f": "a\tb"}, {"id": 2, "f": "c\nd"}],
            "total": 2}
    text = ac.render(rows, {"table": "", "keys": None, "pretty": False})
    lines = text.split("\n")
    assert lines[0] == "id\tf" and lines[1] == "1\ta b" and lines[2] == "2\tc d"
    assert lines[3] == '# {"total":2}'
    compact = ac.render(rows, {"table": None, "keys": None, "pretty": False})
    assert " " not in compact.replace("a\\tb", "").replace("c\\nd", "")
    kept = ac.render([{"a": 1, "b": 2}], {"table": None, "keys": ["a"],
                                          "pretty": False})
    assert kept == '[{"a":1}]'
    assert ac.cap("abcdef", 3).startswith("abc\n# cut 3 of 6")
    assert ac.cap("abc", 0) == "abc"


def test8_ac_end_to_end():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            if body["action"] == "boom":
                reply = {"result": None, "error": "[validation_error] nope",
                         "errorCode": "validation_error", "retryable": False}
            else:
                reply = {"result": {"echo": body["params"]}, "error": None}
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ac.main(["ping", "n=1", "--port", str(port)])
        assert code == 0 and out.getvalue().strip() == '{"echo":{"n":1}}'
        assert seen[-1] == {"action": "ping", "version": 6, "params": {"n": 1}}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ac.main(["boom", "--port", str(port)])
        assert code == 1 and err.getvalue().strip() == \
            "ERROR [validation_error] nope", err.getvalue()
    finally:
        server.shutdown()
        server.server_close()  # else the kernel still accepts and the call waits
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ac.main(["ping", "--port", str(port)])
    assert code == 1 and err.getvalue().startswith("ERROR [unreachable]")


run("1 brief_summary: first sentence, capped", test1_brief_summary)
run("2 plusInfo detail=brief: small, complete, default unchanged", test2_brief_mode)
run("3 plusInfo actions=[...]: just those docs + their recipes", test3_actions_mode)
run("4 actions mode: upstream names, coded errors, close matches", test4_actions_mode_upstream_and_errors)
run("5 docs name the token-saving modes", test5_docs_name_the_modes)
run("6 ac: argument parsing", test6_ac_parsing)
run("7 ac: compact JSON, tables, caps", test7_ac_render)
run("8 ac: end to end against a stub server", test8_ac_end_to_end)

passed = sum(1 for _, ok in RESULTS if ok)
print("\n===== SUMMARY =====\n%d/%d passed" % (passed, len(RESULTS)))
sys.exit(0 if passed == len(RESULTS) else 1)
