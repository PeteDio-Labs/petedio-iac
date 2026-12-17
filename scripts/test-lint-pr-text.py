#!/usr/bin/env python3
"""Prove scripts/lint-pr-text.py flags each claim it names and passes a plain PR. Run: python3 scripts/test-lint-pr-text.py"""
import os
import re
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
# The fixtures are generated from the rules' own patterns, so this file holds no claim text.
import importlib.util
spec = importlib.util.spec_from_file_location("lpt", os.path.join(os.path.dirname(SCRIPT), "lint-pr-text.py"))
lpt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lpt)


def sample(rx):
    """One string a simple pattern matches: first alternative, optional parts dropped."""
    out = re.sub(r"\(\?:([^()|]*)(?:\|[^()]*)?\)\?", "", rx)  # drop optional groups
    out = re.sub(r"\(\?:([^()|]*)(?:\|[^()]*)?\)", r"\1", out)  # keep the first alternative
    out = re.sub(r".\?", "", out)  # drop an optional character
    return out.replace("\\s", " ").replace("\\", "")


samples = [sample(rx) for rx in lpt.CLAIMS]
check_all = all(re.search(rx, sm, re.I) for rx, sm in zip(lpt.CLAIMS, samples))
print(("ok   " if check_all else "FAIL ") + f"each of the {len(samples)} claim patterns matches its generated sample")
if not check_all:
    fails.append("samples")
for i, sm in enumerate(samples):
    case(f"claim pattern {i} is flagged in a body line", "x PET-1", f"ok\n{sm}", 1, "body line 2")
case("a claim in the title is flagged", f"x PET-1 {samples[0]}", "plain body", 1, "title line 1")
case("a waiver passes", "x PET-1", f"{samples[1]} lint-ok: quoting a work item", 0, "found 0")
case("an empty title is an error", "", "PET-1", 1, "read no title")
print(f"{len(fails)} failed")
sys.exit(1 if fails else 0)
