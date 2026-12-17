#!/usr/bin/env python3
"""Offline checks for scripts/codex-status.py: statuses, finding parsing, and the pattern file.

Run: python3 scripts/test-codex-status.py
"""
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("cs", os.path.join(HERE, "codex-status.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)
fails = []


def check(label, ok):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        fails.append(label)


def pr(state="open", head="aaa", reviews=(), limited=False):
    return {"state": state, "head": head, "limited": limited, "reviews": list(reviews)}


def rev(verdict, commit="aaa", at="2026-12-16T00:00:00Z", extra=""):
    return {"commit": commit, "at": at, "body": f"## Codex review: {verdict}\n\n{extra}"}


check("no review is none", cs.status(pr()) == "none")
check("a rate-limit comment is rate-limited", cs.status(pr(limited=True)) == "rate-limited")
check("no blocking findings is clean", cs.status(pr(reviews=[rev("No blocking findings")])) == "clean")
check("changes requested is findings", cs.status(pr(reviews=[rev("Changes requested")])) == "findings")
check("escalate is escalate", cs.status(pr(reviews=[rev("Escalate to Pedro")])) == "escalate")
check("a review of an older head on an open PR is stale", cs.status(pr(reviews=[rev("No blocking findings", commit="old")])) == "stale")
check("a merged PR whose last push was never reviewed is stale", cs.status(pr(state="merged", reviews=[rev("No blocking findings", commit="old")])) == "stale")
check("a merged PR reviewed at its head keeps the verdict", cs.status(pr(state="merged", reviews=[rev("Changes requested")])) == "findings")
check("an empty verdict is a fault, never clean", cs.status(pr(reviews=[{"commit": "aaa", "at": "2026-12-16T00:00:00Z", "body": ""}])) == "fault")
check("an unknown verdict is a fault", cs.status(pr(reviews=[rev("Looks fine")])) == "fault")
check("only the exact Codex bot counts as the reviewer", cs.BOT == "petedio-codex-review[bot]")
check("the newest review wins", cs.status(pr(reviews=[rev("Changes requested", at="2026-12-15T00:00:00Z"), rev("No blocking findings", at="2026-12-16T00:00:00Z")])) == "clean")

body = ("## Codex review: Changes requested\n\n### Findings\n\n"
        "**[P1] Keep the Vault token out of curl's argument list** — `scripts/x.sh:12`\nThe token shows in ps.\n\n"
        "**[P2] Add a regression test** — `scripts/test.sh:3`\nNo test.\n\n### What I checked\n- all\n")
fs = cs.findings_of(body)
check("two findings are parsed with severity and location", [f["sev"] for f in fs] == ["P1", "P2"] and fs[0]["loc"] == "`scripts/x.sh:12`")
check("a finding's text stops at the next finding", "No test" not in fs[0]["text"] and "ps" in fs[0]["text"])

pats = cs.patterns()
ids = [p["id"] for p in pats]
check("pattern ids are unique", len(ids) == len(set(ids)))
check("every pattern compiles", all(re.compile(p["rx"]) for p in pats))
check("a pattern with no rule says why", all(p.get("rule") or p.get("why") for p in pats))
check("the argv finding matches the argv pattern", cs.match(fs[0], pats)["rule"] == "argv")
with open(os.path.join(HERE, "lint-repeat-bugs.py"), encoding="utf-8") as fh:
    src = fh.read()
with open(os.path.join(HERE, "lint-pr-text.py"), encoding="utf-8") as fh:
    src += fh.read()
known = {"pr-text"} | set(re.findall(r"^  (\w+)\s+(?:An?|Any|Every)\b", src, re.M))
check("every rule a pattern names exists in the lint scripts", all(p["rule"] in known for p in pats if p.get("rule")))
with open(os.path.join(HERE, "..", "docs", "codex-findings.md"), encoding="utf-8") as fh:
    doc = fh.read()
check("the catalog page names every rule a pattern names", all(f"`{p['rule']}`" in doc for p in pats if p.get("rule")))
# A failed collection must not leave a cache that a later run would read as complete.
import tempfile
cache = os.path.join(tempfile.mkdtemp(), "cache.json")


def partial(repos, state, days):
    cs.ERRORS.append("repos/x/pulls: simulated failure")
    return [{"repo": "petedio-iac", "n": 1, "state": "open", "head": "aaa", "limited": False, "reviews": []}]


cs.collect = partial


class A:
    pass


a = A()
a.cache = cache
import contextlib
import io
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    cs.cmd_catalog(a, ["petedio-iac"])
check("a collection with errors writes no cache", not os.path.exists(cache) and bool(cs.ERRORS))
print(f"{len(fails)} failed")
sys.exit(1 if fails else 0)
