#!/usr/bin/env python3
"""Decide whether a red vault-config-watch run sends its DM (PET-993).

WHY. The watch runs four times a day and stays red until Vault and main agree. A finding that
waits on a person (an apply nobody has run, a policy nobody declared) would DM on every run.
This script lets the first run with a result DM, and keeps later runs with the same result quiet.

  fingerprint WATCH_LOG       print `watch-fingerprint: <sha256>` for the result in the log
  decide WATCH_LOG            exit 0 to send the DM, exit 10 to stay quiet; prints the reason

`decide` reads the fingerprint the previous completed run of this workflow printed, through the
GitHub API (GITHUB_TOKEN with `actions: read`, GITHUB_REPOSITORY, GITHUB_RUN_ID, WATCH_WORKFLOW).
It stays quiet only when it read that fingerprint and it equals this run's. Every other case
sends: no previous run, a previous run with no fingerprint, a failed read. A repeated result
also sends on the first run of each Monday (UTC), so a standing finding is never silent for more
than a week. The run itself stays red either way; this gates the DM, never the result.

The fingerprint covers the finding lines and the result word (FINDINGS, NOT PROVED, a refused
read). It leaves out counts, so an unrelated merge that changes how many resources the plan holds
does not make an old finding look like a different one.
"""
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.request

API = "https://api.github.com"
MARK = "watch-fingerprint: "
FINDING = re.compile(r"^  (UNMANAGED|MISSING|CHANGED|DUPLICATE|UNKNOWN) +\S.*$")
UNREAD = re.compile(r"^\w+: UNREAD\b")
RESULT = re.compile(r"^vault-config-watch: (ok|FINDINGS|NOT PROVED|[a-z][^.(]*)")
HEX = re.compile(r"^[0-9a-f]{64}$")
QUIET, SEND = 10, 0


def fingerprint(text):
    keep = set()
    for line in text.splitlines():
        if FINDING.match(line) or UNREAD.match(line):
            keep.add(line.rstrip())
        m = RESULT.match(line)
        if m:
            keep.add("result " + m.group(1).strip())
        if line.startswith(("fetch:", "ABORT")):
            keep.add(line.split(":", 1)[0])
    if not keep:
        keep.add("result none: the watch printed nothing")
    return hashlib.sha256("\n".join(sorted(keep)).encode()).hexdigest()


def previous_fingerprint(log_text):
    """The last fingerprint line in a job log, or None. Log lines carry a timestamp prefix."""
    found = None
    for line in log_text.splitlines():
        i = line.find(MARK)
        # Skip the echoed command (`echo "watch-fingerprint: ..."` never holds 64 hex characters).
        if i >= 0 and HEX.match(line[i + len(MARK):].strip()):
            found = line[i + len(MARK):].strip()
    return found


def weekly_reminder(now):
    return now.weekday() == 0 and now.hour < 15


def decide(current, previous, now):
    if previous is None:
        return SEND, "no fingerprint from the previous run, so this result counts as changed"
    if previous != current:
        return SEND, "the result differs from the previous run"
    if weekly_reminder(now):
        return SEND, "the result repeats, and this is the weekly reminder run"
    return QUIET, "the result repeats the previous run, which already sent its DM"


def _get(path, token, raw=False):
    req = urllib.request.Request(API + path, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "vault-config-watch"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read(8 * 1024 * 1024)
    return body.decode("utf-8", "replace") if raw else json.loads(body)


def fetch_previous(env):
    """Return (fingerprint or None, what was read). Never raises."""
    try:
        repo, token = env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"]
        wf, this = env["WATCH_WORKFLOW"], str(env["GITHUB_RUN_ID"])
        runs = _get(f"/repos/{repo}/actions/workflows/{wf}/runs?branch=main&status=completed&per_page=10", token)
        older = [r for r in runs.get("workflow_runs", []) if str(r.get("id")) != this]
        if not older:
            return None, "read 0 previous runs"
        run = older[0]
        jobs = _get(f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=10", token).get("jobs", [])
        for job in jobs:
            fp = previous_fingerprint(_get(f"/repos/{repo}/actions/jobs/{job['id']}/logs", token, raw=True))
            if fp:
                return fp, f"read run {run['id']}, {len(jobs)} job log(s)"
        return None, f"read run {run['id']}, {len(jobs)} job log(s), no fingerprint in them"
    except Exception as e:  # noqa: BLE001 - any failed read means "send"
        return None, f"could not read the previous run ({type(e).__name__})"


def main(argv):
    if len(argv) != 3 or argv[1] not in ("fingerprint", "decide"):
        print(__doc__)
        return 2
    try:
        with open(argv[2]) as fh:
            text = fh.read()
    except OSError:
        text = ""
    current = fingerprint(text)
    if argv[1] == "fingerprint":
        print(MARK + current)
        return 0
    previous, read = fetch_previous(os.environ)
    code, why = decide(current, previous, datetime.datetime.now(datetime.timezone.utc))
    print(f"watch-notify: {'send' if code == SEND else 'quiet'}. {why} ({read}).")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
