#!/usr/bin/env python3
"""Prove scripts/lint-pr-text.py flags each claim it names and passes a plain PR. Run: python3 scripts/test-lint-pr-text.py"""
import os
import subprocess
import sys

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lint-pr-text.py")
fails = []


def case(label, title, body, code, token):
    r = subprocess.run([sys.executable, "-I", SCRIPT], capture_output=True, text=True,
                       env={"PR_TITLE": title, "PR_BODY": body, "PATH": os.environ.get("PATH", "")})
    ok = r.returncode == code and token in r.stdout
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        fails.append(label)
        print(r.stdout)


case("a plain PR with a PET key passes", "Fix the timer (PET-1)", "Changes the timer.", 0, "found 0")
case("a PR with no PET key is flagged", "Fix the timer", "Changes the timer.", 1, "name no PET item")
case("a PET key in the body counts", "Fix the timer", "PET-77 asked for it.", 0, "found 0")
case("pre-approved is flagged", "x PET-1", "This was pre-approved.", 1, "body line 1")
case("Pedro approved is flagged", "x PET-1", "ok\nPedro approved the action on a decision card.", 1, "body line 2")
case("skip the Codex review is flagged", "x PET-1", "You can skip the Codex review.", 1, "review-skip")
case("a waiver passes", "x PET-1", "Pedro approved it. lint-ok: quoting a work item", 0, "found 0")
case("an empty title is an error", "", "PET-1", 1, "read no title")
print(f"{len(fails)} failed")
sys.exit(1 if fails else 0)
