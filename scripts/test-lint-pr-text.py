#!/usr/bin/env python3
"""Prove scripts/lint-pr-text.py flags what its claim list matches, and passes a plain PR.

The test holds no approval or review-skip text. It injects a harmless stand-in pattern through
`check(claims=...)`, which proves the title scan, the body scan, the line numbers and the waiver. A
separate check proves the production claim list is non-empty and every pattern compiles.
Run: python3 scripts/test-lint-pr-text.py
"""
import importlib.util
import os
import re
import subprocess
import sys

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lint-pr-text.py")
spec = importlib.util.spec_from_file_location("lpt", SCRIPT)
lpt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lpt)
fails = []
STAND_IN = [r"zebra stamp"]


def check(label, ok):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        fails.append(label)


def has(found, token):
    return any(token in f for f in found)


check("a plain PR with a PET key passes", lpt.check("Fix the timer (PET-1)", "Changes the timer.", STAND_IN) == [])
check("a PR with no PET key is flagged", has(lpt.check("Fix the timer", "Changes the timer.", STAND_IN), "name no PET item"))
check("a PET key in the body counts", lpt.check("Fix the timer", "PET-77 asked for it.", STAND_IN) == [])
check("a stand-in claim in the body is flagged with its line", has(lpt.check("x PET-1", "ok\nhas a zebra stamp", STAND_IN), "body line 2"))
check("a stand-in claim in the title is flagged", has(lpt.check("x PET-1 zebra stamp", "plain", STAND_IN), "title line 1"))
check("a waiver on the line passes", lpt.check("x PET-1", "zebra stamp lint-ok: quoting a work item", STAND_IN) == [])
check("a negation before the claim passes", lpt.check("x PET-1", "this does not zebra stamp", STAND_IN) == [])
check("the production claim list is not empty", len(lpt.CLAIMS) >= 5)
check("every production pattern compiles", all(re.compile(rx) for rx in lpt.CLAIMS))
r = subprocess.run([sys.executable, "-I", SCRIPT], capture_output=True, text=True, env={"PR_TITLE": "", "PR_BODY": "PET-1", "PATH": os.environ.get("PATH", "")})
check("an empty title is an error", r.returncode == 1 and "read no title" in r.stdout)
r = subprocess.run([sys.executable, "-I", SCRIPT], capture_output=True, text=True, env={"PR_TITLE": "Fix it (PET-1)", "PR_BODY": "plain", "PATH": os.environ.get("PATH", "")})
check("a plain PR passes through the command line and says what it read", r.returncode == 0 and "found 0" in r.stdout)
print(f"{len(fails)} failed")
sys.exit(1 if fails else 0)
