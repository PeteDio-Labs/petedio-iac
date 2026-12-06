#!/usr/bin/env python3
"""Decide whether a red vault-config-watch run sends its DM (PET-993).

WHY. The watch runs four times a day and stays red until Vault and main agree. A finding that
waits on a person (an apply nobody has run, a policy nobody declared) would DM on every run.
This script lets the first run with a result DM, and keeps later runs with the same result quiet.

  fingerprint WATCH_LOG       print the sha256 of the result in the log
  decide WATCH_LOG            exit 0 to send the DM, exit 10 to stay quiet; prints the reason
  sent WATCH_LOG              print the marker a run prints after its DM was delivered

MARKERS. A run that delivered its DM prints `watch-dm-sent: <sha256> <date>`. A run that stays
quiet prints `watch-dm-quiet: <sha256> <date>` with the date of the DM it relies on, so the
date carries through a chain of quiet runs. `decide` reads the marker of the previous completed
run of this workflow through the GitHub API (GITHUB_TOKEN with `actions: read`,
GITHUB_REPOSITORY, GITHUB_RUN_ID, WATCH_WORKFLOW).

It stays quiet only when it read a marker, the marker's fingerprint equals this run's, and the
DM it names is less than 7 days old. Every other case sends: no previous run, a previous run
with no marker (green, or its DM failed), a failed read, an older DM. So a failed DM is retried
by the next run, and a standing finding is repeated once a week. The run stays red either way;
this gates the DM, never the result.

The fingerprint covers each finding line with the kind it sits under, the result word and any
ABORT line. It leaves out counts, so an unrelated merge that changes how many resources the plan
holds does not make an old finding look like a different one.
"""
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

API = "https://api.github.com"
SENT, QUIET_MARK = "watch-dm-sent: ", "watch-dm-quiet: "
# A job log line is `<timestamp> <text>`. The marker must be the whole text of its line, so a
# name from Vault that the watch prints inside a finding line can never read as a marker.
MARKER = re.compile(r"^(?:\ufeff)?\d{4}-\d{2}-\d{2}T[0-9:.]+Z watch-dm-(?:sent|quiet): ([0-9a-f]{64}) (\d{4}-\d{2}-\d{2})$")
EVENTS = ("schedule", "workflow_dispatch")
KIND = re.compile(r"^(\w+): (?:\d+ in Vault|UNREAD\b)")
# A finding line must be whole: its keyword, a name, and the sentence the watch ends it with.
# A name from Vault that holds a newline breaks its line, the broken line is not counted, and
# the count check below then refuses to compare the result.
FINDING = re.compile(r"^  (?:(UNMANAGED) +\S.* is in Vault and main does not declare it"
                     r"|(MISSING) +\S.* is declared on main and Vault does not hold it"
                     r"|(CHANGED|DUPLICATE|UNKNOWN) +\S.*)$")
# A drift note is not a finding, but it is part of the result: a hand edit of a resource whose
# plan already differs adds only this line. It stays until an apply, so it is stable.
DRIFT = re.compile(r"^  note: drift ")
BROKEN = re.compile(r"^  (UNMANAGED|MISSING|CHANGED|DUPLICATE|UNKNOWN)\b")
COUNTED = ("UNMANAGED", "MISSING", "CHANGED", "DUPLICATE")
SUMMARY = re.compile(r"examined (\d+) planned resources .*\((\d+) managed names\): (\d+) finding\(s\)")
NOISE = re.compile(r"Refreshing state\.\.\.|^\s*$")
MASK = re.compile(r"\b[0-9a-f]{8}(?:-?[0-9a-f]{4,})+\b|\b[0-9a-f]{12,}\b|\d+", re.I)
UNREAD = re.compile(r"^\w+: UNREAD\b")
RESULT = re.compile(r"^vault-config-watch: (ok|FINDINGS|NOT PROVED|[a-z][^.]*)")
REDIRECT_OK = ("https://",)
REPEAT_DAYS = 7
QUIET, SEND = 10, 0


def fingerprint(text):
    """Hash the result. A list, not a set: two equal lines are two findings."""
    keep, kind, result, counted, claimed, broken = [], "-", False, 0, None, False
    kinds = set()
    # split("\n"), never splitlines(): that also splits on \r, \x0c, \x85 and U+2028, which
    # would let two different names read as one line. vault-config-watch.py prints an odd name
    # as one quoted token, so this and the checks below are a second line of defence.
    for line in text.split("\n"):
        m = KIND.match(line)
        if m:
            broken = broken or m.group(1) in kinds      # each kind prints its header once
            kind = m.group(1)
            kinds.add(kind)
        m = FINDING.match(line)
        if m:
            # CHANGED, DUPLICATE and UNKNOWN name an address and print after the kinds.
            word = m.group(1) or m.group(2) or m.group(3)
            under = kind if word in ("UNMANAGED", "MISSING") else "-"
            counted += word in COUNTED
            keep.append(f"{under}|{line.rstrip()}")
        elif BROKEN.match(line):
            broken = True
        elif DRIFT.match(line):
            keep.append(line.rstrip())
        elif UNREAD.match(line):
            keep.append(line.rstrip())
        m = RESULT.match(line)
        if m:
            result = True
            keep.append("result " + m.group(1).strip())
            c = SUMMARY.search(line)
            if c:
                claimed = int(c.group(3))
                keep.append(f"planned {'none' if c.group(1) == '0' else 'some'}, managed {'none' if c.group(2) == '0' else 'some'}")
    if not result:
        # No result line: the watch stopped early (a refused static check, a failed init, plan
        # or fetch, a crash). Nothing else tells those apart, so every line counts, with digits
        # masked so a count or a timestamp does not make one failure look like two.
        # Ids and terraform's refresh lines are masked or dropped for the same reason.
        keep += ["early|" + MASK.sub("N", ln.rstrip()) for ln in text.split("\n") if not NOISE.search(ln)]
        keep.append("result none")
    elif broken or (claimed is not None and claimed != counted):
        # A finding line is not whole, or the summary counts a finding this parse did not see
        # as a line. The result cannot be compared, so it never equals an earlier one.
        keep.append("uncomparable " + os.urandom(16).hex())
    return hashlib.sha256("\n".join(sorted(keep)).encode()).hexdigest()


def previous_marker(log_text):
    """The last marker in a job log as (fingerprint, date), or None. Log lines carry a timestamp
    prefix. An echoed command never matches: it holds no 64 hex characters before a date."""
    found = None
    for line in log_text.split("\n"):
        m = MARKER.match(line.rstrip("\r"))
        if m:
            try:
                found = (m.group(1), datetime.date.fromisoformat(m.group(2)))
            except ValueError:
                continue
    return found


def decide(current, previous, today):
    """Return (code, reason, date of the DM this run relies on or None)."""
    if previous is None:
        return SEND, "the previous run delivered no DM for any result", None
    fp, when = previous
    if fp != current:
        return SEND, "the result differs from the one the last DM reported", None
    age = (today - when).days
    if age >= REPEAT_DAYS or age < 0:
        return SEND, f"the result repeats, and its DM is {age} days old", None
    return QUIET, f"the result repeats the one a DM reported on {when.isoformat()}", when


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _get(path, token, raw=False):
    """GET from the API. A redirect (the job log's signed URL) is followed once, without the
    token: urllib would forward the Authorization header to the storage host."""
    req = urllib.request.Request(API + path, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "vault-config-watch"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=20) as resp:
            body = resp.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        where = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        if not where or not where.startswith(REDIRECT_OK):
            raise
        plain = urllib.request.Request(where, headers={"User-Agent": "vault-config-watch"})
        with urllib.request.build_opener(_NoRedirect).open(plain, timeout=30) as resp:
            body = resp.read(8 * 1024 * 1024)
    return body.decode("utf-8", "replace") if raw else json.loads(body)


def trusted(run, repo, wf):
    return ((run.get("head_repository") or {}).get("full_name") == repo
            and (run.get("repository") or {}).get("full_name") == repo
            and run.get("event") in EVENTS
            and run.get("head_branch") == "main"
            and run.get("path") == f".github/workflows/{wf}")


def fetch_previous(env, get=_get):
    """Return (marker or None, what was read). Never raises."""
    try:
        repo, token = env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"]
        wf, this = env["WATCH_WORKFLOW"], str(env["GITHUB_RUN_ID"])
        runs = get(f"/repos/{repo}/actions/workflows/{wf}/runs?branch=main&status=completed&per_page=10", token)
        listed = [r for r in runs.get("workflow_runs", []) if str(r.get("id")) != this]
        if not listed:
            return None, "read 0 previous runs"
        # The newest other run must be this repository's own scheduled or dispatched run of this
        # workflow file on main. A pull request from a fork whose branch is named main is listed
        # under branch=main too, and its copy of the workflow could print any marker.
        run = listed[0]
        if not trusted(run, repo, wf):
            return None, f"run {run.get('id')} is not this repository's own run of {wf} on main"
        jobs = get(f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=10", token).get("jobs", [])
        for job in jobs:
            mark = previous_marker(get(f"/repos/{repo}/actions/jobs/{job['id']}/logs", token, True))
            if mark:
                return mark, f"read run {run['id']}, {len(jobs)} job log(s)"
        return None, f"read run {run['id']}, {len(jobs)} job log(s), no DM marker in them"
    except Exception as e:  # noqa: BLE001 - any failed read means "send"
        return None, f"could not read the previous run ({type(e).__name__})"


def main(argv):
    if len(argv) != 3 or argv[1] not in ("fingerprint", "decide", "sent"):
        print(__doc__)
        return 2
    try:
        with open(argv[2], newline="") as fh:  # no newline translation: \r stays inside its line
            text = fh.read()
    except OSError:
        text = ""
    current = fingerprint(text)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if argv[1] == "fingerprint":
        print(current)
        return 0
    if argv[1] == "sent":
        print(f"{SENT}{current} {today.isoformat()}")
        return 0
    previous, read = fetch_previous(os.environ)
    code, why, when = decide(current, previous, today)
    print(f"watch-notify: {'send' if code == SEND else 'quiet'}. {why} ({read}).")
    if code == QUIET:
        print(f"{QUIET_MARK}{current} {when.isoformat()}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
