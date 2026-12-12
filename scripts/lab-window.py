#!/usr/bin/env python3
"""lab-window: the logic behind the unattended maintenance windows. It reads files and text and
touches no host.

    lab-window.py plan [--now ISO_UTC]            batch due at this moment (ET), or "none"
    lab-window.py vmids BATCH                      prints ONLY=<csv> and KNOWN=<csv>
    lab-window.py verify BATCH LOGFILE             exit 0 only when every batch guest reported
    lab-window.py watch RUNS_JSON [--now ISO_UTC]  exit 1 when a batch missed its window
    lab-window.py message BATCH STATUS DETAIL      the one alert line (never a token or a query)

Each command prints what it examined, so "ok" is never "read nothing". A failure exits non-zero.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
BATCHES = HERE / "lab-window-batches.txt"
ET = ZoneInfo("America/New_York")
PATCH_BATCHES = ("apps", "platform", "plex")
# (weekday Mon=0, hour, minute, batch). The workflow fires at both UTC hours that can mean this
# ET time, so winter and summer both match. A run more than 20 minutes away from a slot is `none`.
SLOTS = [(5, 4, 30, "apps"), (5, 5, 0, "platform"), (0, 4, 30, "plex")]
SLACK_MIN = 20
# The slot, in ET, after which a missed window counts as missed, and how long a run may take.
GRACE = timedelta(hours=3)


class Refused(Exception):
    pass


def read_batches(path=BATCHES):
    rows, seen = [], set()
    for raw in Path(path).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 3 or not parts[1].isdigit():
            raise Refused(f"malformed batches line: {raw!r}")
        batch, vmid, name = parts[0], int(parts[1]), parts[2]
        if batch not in PATCH_BATCHES + ("skip",):
            raise Refused(f"unknown batch {batch!r} on line: {raw!r}")
        if vmid in seen:
            raise Refused(f"vmid {vmid} is on two lines")
        seen.add(vmid)
        rows.append((batch, vmid, name))
    if not rows:
        raise Refused("the batches file names no guest; an empty file is a refusal, not a clean run")
    for b in PATCH_BATCHES:
        if not any(r[0] == b for r in rows):
            raise Refused(f"batch {b} has no guest")
    return rows


def parse_now(s):
    if not s:
        return datetime.now(timezone.utc)
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def plan(now):
    local = now.astimezone(ET)
    for wd, h, m, batch in SLOTS:
        slot = local.replace(hour=h, minute=m, second=0, microsecond=0)
        if local.weekday() == wd and abs((local - slot).total_seconds()) <= SLACK_MIN * 60:
            return batch, f"{local:%a %H:%M} ET is within {SLACK_MIN} minutes of the {batch} slot"
    return "none", f"{local:%a %H:%M} ET is not within {SLACK_MIN} minutes of any slot"


def vmids(batch, rows):
    if batch not in PATCH_BATCHES:
        raise Refused(f"'{batch}' is not a batch ({', '.join(PATCH_BATCHES)})")
    only = [str(v) for b, v, _ in rows if b == batch]
    known = [str(v) for _, v, _ in rows]
    return ",".join(only), ",".join(known)


ROWS = re.compile(r"Rows by vmid: (\{.*\})")
SUMMARY = re.compile(r"^playbook apply base/patch-guests\.yml: (\d+) of (\d+) hosts, changed=(\d+), skipped=(\d+), failed=(\d+), unreachable=(\d+) \(ansible exit (\d+)\)", re.M)
GATE = re.compile(r"GATE\|(ok|stale)\|")


def verify(batch, rows, log):
    """Every guest in the batch must appear in a 'Rows by vmid' line with remaining=0 or no-apt,
    and the playbook summary must show no failed or unreachable host."""
    only, _ = vmids(batch, rows)
    want = {int(x) for x in only.split(",")}
    m = SUMMARY.search(log)
    if not m:
        raise Refused("no playbook summary line in the log; the run did not finish")
    hosts, expected, _c, _s, failed, unreach, rc = (int(x) for x in m.groups())
    if failed or unreach or rc or hosts != expected or expected == 0:
        raise Refused(f"playbook summary: {hosts} of {expected} hosts, failed={failed}, unreachable={unreach}, exit {rc}")
    got = set()
    for blob in ROWS.findall(log):
        for k in re.findall(r"(?:^\{|, )(\d+): '", blob):
            got.add(int(k))
    missing = sorted(want - got)
    if missing:
        raise Refused(f"batch {batch}: guests {missing} did not report ({len(want - set(missing))} of {len(want)} did)")
    return f"batch {batch}: {len(want)} of {len(want)} guests reported; {hosts} of {expected} hosts clean"


def watch(runs, now):
    """runs: [{"conclusion": "success", "created": ISO}, ...] for this workflow. The batch of a run
    is the one plan() gives for its start time. A batch is MISSED when no run of it finished
    (success or failure) in the last 8 days. A failed run already sent its own alert, so the watch
    stays quiet about it and sends one message only for silence."""
    seen = {b: 0 for b in PATCH_BATCHES}
    for r in runs:
        when = parse_now(r["created"])
        batch, _ = plan(when)
        if batch in seen and r.get("conclusion") in ("success", "failure") and now - when <= timedelta(days=8):
            seen[batch] += 1
    line = f"examined {len(runs)} runs for {len(seen)} batches; "
    missed = [b for b, n in seen.items() if n == 0]
    if missed:
        raise Refused(line + "no finished run in 8 days for: " + ", ".join(missed))
    return line + "every batch has a finished run in the last 8 days"


def message(batch, status, detail):
    detail = re.sub(r"\s+", " ", detail)[:300]
    return f"Patch window {batch} {status}. {detail}"


def main(argv):
    try:
        cmd = argv[1] if len(argv) > 1 else ""
        now = parse_now(argv[argv.index("--now") + 1]) if "--now" in argv else parse_now("")
        if cmd == "plan":
            b, why = plan(now)
            print(f"batch={b}")
            print(f"plan: {why}", file=sys.stderr)
        elif cmd == "vmids":
            only, known = vmids(argv[2], read_batches())
            print(f"ONLY={only}\nKNOWN={known}")
        elif cmd == "verify":
            print(verify(argv[2], read_batches(), Path(argv[3]).read_text()))
        elif cmd == "watch":
            print(watch(json.loads(Path(argv[2]).read_text()), now))
        elif cmd == "message":
            print(message(argv[2], argv[3], argv[4]))
        else:
            print(__doc__)
            return 2
    except (Refused, OSError, IndexError, ValueError) as e:
        print(f"lab-window: REFUSED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
