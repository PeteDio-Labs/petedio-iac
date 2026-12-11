#!/usr/bin/env python3
"""Test roles/vault-release-watch's script (PET-947) without Vault, GitHub or Prometheus.

The failures this guards against are silent ones: a changelog format change that reads as "nothing
newer", a failed read that leaves a fresh-looking metrics file, a security release counted as a plain
update, and an unreleased heading counted as a release.

Run:  python3 scripts/test-vault-release-watch.py
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT = os.path.join(ROOT, "ansible", "roles", "vault-release-watch", "files", "vault-release-watch.py")
spec = importlib.util.spec_from_file_location("vault_release_watch", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.CA = os.path.join(ROOT, "environments", "homelab", "vault-ca.crt")  # a real PEM: the script verifies against one

failures = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else ": " + str(detail)))
    if not ok:
        failures.append(name)


CHANGELOG = """# Vault CHANGELOG

## Previous versions
- [v1.10.0 - v1.15.16](CHANGELOG-v1.10-v1.15.md)

## 2.1.0 (Unreleased)
### December 1, 2026

SECURITY:

* core: this one is not released yet.

## 2.0.4
### November 20, 2026

SECURITY:

* acl: Fix privilege-escalation vulnerability.

CHANGES:

* ui: a change.

## 2.0.3
### November 10, 2026

IMPROVEMENTS:

* core: Update a dependency. Mentions CVE-2026-0001 in passing.

## 2.0.2
### November 1, 2026

BUG FIXES:

* core: a fix.

## 2.0.1
### October 20, 2026

BUG FIXES:

* core: an older fix.

## 1.18.0
## October 9, 2024

SECURITY:

* old format, older than anything installed.
"""

secs = m.sections(CHANGELOG)
check("unreleased heading is skipped", "2.1.0" not in secs, sorted(secs))
check("both date heading styles read", secs["2.0.4"][0] and secs["1.18.0"][0], secs.keys())
check("previous-versions block is not a section", set(secs) == {"2.0.4", "2.0.3", "2.0.2", "2.0.1", "1.18.0"}, sorted(secs))

f = m.assess("2.0.1", secs)
check("two security releases newer than 2.0.1", f["security"] == 2 and f["security_versions"] == ["2.0.4", "2.0.3"], f)
check("three releases newer", f["behind"] == 3 and f["latest"] == "2.0.4", f)
check("oldest security release is 2.0.3's date", f["oldest_security"] == secs["2.0.3"][0], f)

f = m.assess("2.0.3", secs)
check("only 2.0.4 is newer and it is a security release", f["behind"] == 1 and f["security"] == 1, f)
f = m.assess("2.0.4", secs)
check("up to date reads zero and keeps latest equal to installed", f["behind"] == 0 and f["security"] == 0 and f["latest"] == "2.0.4" and f["oldest_security"] == 0, f)

plain = CHANGELOG.replace("SECURITY:\n\n* acl: Fix privilege-escalation vulnerability.", "BUG FIXES:\n\n* acl: a fix.").replace("CVE-2026-0001", "an item")
f = m.assess("2.0.1", m.sections(plain))
check("no SECURITY heading and no CVE reads as a plain update", f["behind"] == 3 and f["security"] == 0, f)

f = m.assess("9.9.9", secs)
check("an installed version missing from the changelog is flagged", f["installed_in_changelog"] is False, f)

undated = CHANGELOG.replace("### November 20, 2026\n", "")
try:
    m.assess("2.0.1", m.sections(undated))
    check("a newer section with no date raises", False, "no error")
except RuntimeError as err:
    check("a newer section with no date raises", "2.0.4" in str(err), err)

# render: labels, every metric, parseable lines.
text = m.render(m.assess("2.0.1", secs), 1234)
check("render carries installed, latest and count labels", 'installed="2.0.1",latest="2.0.4",newer="3",security="2"' in text, text)
for name in ("vault_release_last_ok_run_timestamp_seconds", "vault_release_versions_behind", "vault_release_security_behind",
             "vault_release_security_oldest_timestamp_seconds", "vault_release_changelog_ok"):
    check("render has " + name, any(l.startswith(name) for l in text.splitlines()), text)

# A new security release on an OLDER line leaves `latest` alone and must still be a new alert series.
spec2 = importlib.util.spec_from_file_location("metric_alerts", os.path.join(ROOT, "ansible", "roles", "metric-alerts", "files", "metric-alerts.py"))
ma = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(ma)


def series_of(text, metric):
    for line in text.splitlines():
        if line.startswith(metric + "{"):
            labels = dict(kv.split("=", 1) for kv in line[line.index("{") + 1:line.index("}")].split(","))
            return {"metric": {k: v.strip('"') for k, v in labels.items()}, "value": [0, line.rsplit(" ", 1)[1]]}
    raise AssertionError(metric)


LINES = """## 2.0.4
### November 20, 2026

SECURITY:

* acl: a fix on the 2.0 line.

## 1.19.5
### November 10, 2026

SECURITY:

* core: a fix on the 1.19 line.

## 1.19.0
### October 1, 2026

BUG FIXES:

* core: the installed release.
"""
patched = LINES.replace("## 1.19.5", "## 1.19.6\n### November 25, 2026\n\nSECURITY:\n\n* core: a later 1.19 patch.\n\n## 1.19.5", 1)
first = series_of(m.render(m.assess("1.19.0", m.sections(LINES)), 1), "vault_release_security_behind")
second = series_of(m.render(m.assess("1.19.0", m.sections(patched)), 1), "vault_release_security_behind")
check("the patched changelog keeps latest the same", first["metric"]["latest"] == second["metric"]["latest"] == "2.0.4" and first["metric"] != second["metric"], (first, second))
sent = []
rule = {"name": "vault-security-release", "summary": "x", "expr": "x", "for_runs": 1}
_, _, st = ma.evaluate([rule], {}, query_fn=lambda e: [first], post_fn=lambda t: sent.append(t) or True, event_fn=lambda *a: True, quiet_fn=lambda _: False)
_, _, st = ma.evaluate([rule], st, query_fn=lambda e: [first], post_fn=lambda t: sent.append(t) or True, event_fn=lambda *a: True, quiet_fn=lambda _: False)
check("the same release set posts once", len(sent) == 1, sent)
_, _, st = ma.evaluate([rule], st, query_fn=lambda e: [second], post_fn=lambda t: sent.append(t) or True, event_fn=lambda *a: True, quiet_fn=lambda _: False)
check("a new security patch on an older line posts again", any("security=3" in t and "FIRING" in t for t in sent[1:]), sent)

# installed_version: sealed and enterprise-suffixed answers still read; no version raises.
ok_fetch = lambda url, ctx=None: json.dumps({"version": "2.0.1+ent", "sealed": True})
check("version reads through a sealed answer and strips +ent", m.installed_version(ok_fetch) == "2.0.1")
try:
    m.installed_version(lambda url, ctx=None: json.dumps({"sealed": True}))
    check("a health answer with no version raises", False, "no error")
except RuntimeError:
    check("a health answer with no version raises", True)

# run(): the file is written on success, and a failed read leaves the old file alone and exits 1.
with tempfile.TemporaryDirectory() as d:
    m.OUT = os.path.join(d, "vault_release.prom")

    def fetch(url, ctx=None):
        if url == m.HEALTH:
            return json.dumps({"version": "2.0.1"})
        if url == m.CHANGELOG:
            return CHANGELOG
        raise AssertionError(url)

    buf = io.StringIO()
    with redirect_stdout(buf):
        f = m.run(write=True, fetch=fetch, now=lambda: 1000)
    body = open(m.OUT).read()
    check("run writes the metrics file", "vault_release_security_behind" in body and "1000" in body, body)
    check("run prints what it read", "installed 2.0.1" in buf.getvalue() and "security: 2" in buf.getvalue(), buf.getvalue())

    before = open(m.OUT).read()

    def broken(url, ctx=None):
        if url == m.CHANGELOG:
            raise OSError("github unreachable")
        return fetch(url, ctx)

    m.get = broken
    orig_run = m.run
    m.run = lambda write, fetch=broken, now=None: orig_run(write, fetch=broken)
    err = io.StringIO()
    with redirect_stderr(err), redirect_stdout(io.StringIO()):
        rc = m.main(["vault-release-watch"])
    check("a failed changelog read exits 1", rc == 1, rc)
    check("a failed read says so", "FAILED" in err.getvalue(), err.getvalue())
    check("a failed read leaves the old metrics file untouched", open(m.OUT).read() == before)
    m.run = orig_run

    def empty(url, ctx=None):
        return json.dumps({"version": "2.0.1"}) if url == m.HEALTH else "# no sections here"

    try:
        m.run(write=True, fetch=empty)
        check("an empty changelog raises", False, "no error")
    except RuntimeError:
        check("an empty changelog raises", True)
    check("an empty changelog leaves the file alone", open(m.OUT).read() == before)

print("%d failures" % len(failures))
sys.exit(1 if failures else 0)
