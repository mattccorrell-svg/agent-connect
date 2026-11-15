"""Headless checks for fixes Agent Connect makes to inherited upstream
AnkiConnect actions.

Run with: <anki-python> tests/headless_upstream_fixes_test.py   (see tests/run_all.py)
"""
import ast
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _method_source(name):
    path = os.path.join(REPO, "connect_plus", "__init__.py")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError("no method " + name)


def test1_gui_exit_anki_timer_survives():
    # A parentless local QTimer can be garbage-collected before it fires,
    # leaving Anki open (seen in offscreen sandboxes, 2026-11-15).
    body = _method_source("guiExitAnki")
    assert "QTimer.singleShot(" in body, body
    assert "QTimer()" not in body, body


failures = 0
for name, fn in [("1 guiExitAnki timer cannot be collected early",
                  test1_gui_exit_anki_timer_survives)]:
    try:
        fn()
        print("PASS  " + name)
    except Exception as err:
        failures += 1
        print("FAIL  %s: %s" % (name, err))
print("\n===== SUMMARY =====\n%d/1 passed" % (1 - failures))
sys.exit(1 if failures else 0)
