#!/usr/bin/env python3
"""vault-release-watch: compare the running Vault with HashiCorp's newest stable release, and write
Prometheus textfile metrics that roles/metric-alerts turns into a DM. Managed by Ansible:
roles/vault-release-watch (PET-947).

Vault answers on the public internet, so a release that fixes a vulnerability matters within
hours. The script reads two things and prints what it read:

  installed  the version Vault reports on /v1/sys/health (no token), checked against the lab CA
  changelog  Vault's CHANGELOG.md on GitHub. Each `## x.y.z` section is a released version, and
             the `### Month D, YYYY` line under it is its date. A release counts as a security
             release when its section holds a `SECURITY:` heading or a CVE number.

A read that fails never reads as "up to date". The script exits non-zero and leaves the metrics
that say it last succeeded as they were, so the stale-run rule pages. Metrics, one file, written
atomically:

  vault_release_last_ok_run_timestamp_seconds
  vault_release_versions_behind{installed,latest,newer,security}
  vault_release_security_behind{installed,latest,newer,security}      stable releases newer than installed whose section is a security fix
  vault_release_security_oldest_timestamp_seconds      publication time of the oldest such release, 0 when none
  vault_release_changelog_ok                           0 when the installed version has no section in the changelog, so the list of newer ones cannot be trusted

  vault-release-watch          read, print, write the metrics
  vault-release-watch --check  read and print, write nothing
"""
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone

HEALTH = os.environ.get("VAULT_RELEASE_HEALTH", "https://192.168.50.223:8200/v1/sys/health?standbyok=true&sealedcode=200&uninitcode=200")
CA = os.environ.get("VAULT_RELEASE_CA", "/etc/vault-release-watch/vault-ca.crt")
CHANGELOG = os.environ.get("VAULT_RELEASE_CHANGELOG", "https://raw.githubusercontent.com/hashicorp/vault/main/CHANGELOG.md")
OUT = os.environ.get("VAULT_RELEASE_OUT", "/var/lib/prometheus/node-exporter/vault_release.prom")
UA = "petedio-vault-release-watch"
STABLE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def get(url, context=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30, context=context) as resp:
        return resp.read().decode("utf-8", "replace")


def installed_version(fetch=get):
    ctx = ssl.create_default_context(cafile=CA)
    body = json.loads(fetch(HEALTH, ctx))
    raw = str(body.get("version", ""))
    m = re.match(r"^(\d+\.\d+\.\d+)", raw)
    if not m:
        raise RuntimeError("Vault's health answer carried no version: %r" % raw[:40])
    return m.group(1)


def key(version):
    return tuple(int(x) for x in STABLE.match(version).groups())


def sections(text):
    """Split CHANGELOG.md into {version: (epoch or None, body)} for released versions.

    A heading marked Unreleased is skipped. The date is the `## Month D, YYYY` or `### Month D, YYYY`
    line under the heading, and None when it cannot be read: assess() refuses a None date on a
    version it has to judge, so a changed format never reads as "nothing newer"."""
    parts = re.split(r"(?m)^## (\d+\.\d+\.\d+)(.*)$", text)
    out = {}
    for i in range(1, len(parts) - 2, 3):
        version, rest, body = parts[i], parts[i + 1], parts[i + 2]
        if "unreleased" in rest.lower():
            continue
        m = re.match(r"\s*#{2,3} ([A-Z][a-z]+ \d{1,2}, \d{4})", body)
        epoch = None
        if m:
            try:
                epoch = int(datetime.strptime(m.group(1), "%B %d, %Y").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                epoch = None
        out[version] = (epoch, body)
    return out


def is_security(section):
    return bool(re.search(r"(?m)^SECURITY:|CVE-\d{4}-\d+", section))


def assess(installed, secs):
    """Return the facts the metrics carry. `secs` is the output of sections()."""
    newer = sorted(((v, t) for v, (t, _) in secs.items() if key(v) > key(installed)),
                   key=lambda x: key(x[0]), reverse=True)
    undated = [v for v, t in newer if t is None]
    if undated:
        raise RuntimeError("changelog sections newer than the installed version have no readable date: %s" % undated)
    security = [(v, t) for v, t in newer if is_security(secs[v][1])]
    return {
        "installed": installed,
        "latest": newer[0][0] if newer else installed,
        "behind": len(newer),
        "security": len(security),
        "security_versions": [v for v, _ in security],
        "oldest_security": min((t for _, t in security), default=0),
        "installed_in_changelog": installed in secs,
    }


def render(f, now):
    # The labels are the alert's identity (roles/metric-alerts keys state by them). The two counts
    # mean a release newer than the one already posted is a new series and posts again, even when
    # `latest` stays put because the new release belongs to an older line, such as a 1.19 patch.
    lab = 'installed="%s",latest="%s",newer="%d",security="%d"' % (f["installed"], f["latest"], f["behind"], f["security"])
    return "\n".join([
        "# HELP vault_release_last_ok_run_timestamp_seconds Last run that read Vault and the changelog.",
        "# TYPE vault_release_last_ok_run_timestamp_seconds gauge",
        "vault_release_last_ok_run_timestamp_seconds %d" % now,
        "# TYPE vault_release_versions_behind gauge",
        "vault_release_versions_behind{%s} %d" % (lab, f["behind"]),
        "# TYPE vault_release_security_behind gauge",
        "vault_release_security_behind{%s} %d" % (lab, f["security"]),
        "# TYPE vault_release_security_oldest_timestamp_seconds gauge",
        "vault_release_security_oldest_timestamp_seconds{%s} %d" % (lab, f["oldest_security"]),
        "# TYPE vault_release_changelog_ok gauge",
        "vault_release_changelog_ok{%s} %d" % (lab, 1 if f["installed_in_changelog"] else 0),
        "",
    ])


def write_atomic(path, text):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".vault_release.")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def run(write, fetch=get, now=time.time):
    inst = installed_version(fetch)
    secs = sections(fetch(CHANGELOG))
    if not secs:
        raise RuntimeError("the changelog held no version sections, so no release could be judged")
    f = assess(inst, secs)
    print("installed %s; changelog read: %d released versions, newest %s" %
          (inst, len(secs), max(secs, key=key)))
    print("newer than installed: %d; security: %d %s; installed version found in the changelog: %s" %
          (f["behind"], f["security"], f["security_versions"] or "", "yes" if f["installed_in_changelog"] else "NO"))
    if write:
        write_atomic(OUT, render(f, int(now())))
        print("wrote %s" % OUT)
    return f


def main(argv):
    if argv[1:] not in ([], ["--check"]):
        print("usage: vault-release-watch [--check]", file=sys.stderr)
        return 2
    try:
        run(write=not argv[1:])
    except Exception as err:  # noqa: BLE001 - any failed read is a failed run, never a quiet one
        print("vault-release-watch: FAILED: %s" % err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
