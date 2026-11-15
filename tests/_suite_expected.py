"""The pinned release contract every suite checks against.

One place to bump per revision: the suites assert core.py / plusInfo /
README / SPEC / SKILL against THESE numbers, so a drifted registry or a
forgotten doc still fails loudly, but a new revision edits one file.
"""
ACTIONS = 52
VERSION = "1.7.0"
SPEC_REVISION = 23
