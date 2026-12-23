#!/usr/bin/env python3
"""lab-window: the logic behind the unattended maintenance windows. It reads files and text and
touches no host.

    lab-window.py plan --cron "M H * * D" [--now ISO_UTC]
                                                   batch for a schedule entry, "none" in the wrong DST hour, and late=true past 20 minutes
    lab-window.py vmids BATCH                      prints ONLY=<csv> and KNOWN=<csv>
    lab-window.py verify BATCH LOGFILE             exit 0 only when every batch guest reported
    lab-window.py watch RUNS_JSON [--now ISO_UTC]  exit 1 when a batch never patched in 8 days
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
# `rest` is never a window slot. A person runs it with a lab-write tap: playbook_apply base/patch-guests.yml batch=rest.
MANUAL_BATCHES = ("rest",)
# (weekday Mon=0, hour, minute, batch). The workflow fires at both UTC hours that can mean this
# ET time, so winter and summer both match, and plan() drops the wrong one. A run more than 20 minutes away from a slot is `none`.
SLOTS = [(5, 4, 30, "apps"), (5, 5, 0, "platform"), (0, 4, 30, "plex")]
# A run that starts later than this after its slot is refused, not patched, because its Kuma window
# would be closing. 20 minutes late plus the 28-minute patch step must end inside each window
# (uptime_kuma_maintenances: apps and plex 04:25 for 60 minutes, platform 04:55 for 90).
MAX_LATE_MIN = 20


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
        if batch not in PATCH_BATCHES + MANUAL_BATCHES + ("skip",):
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


def plan(now, cron):
    """The batch for one schedule entry. Each entry names ONE UTC hour, so the entry tells the two
    firings of a slot apart however late GitHub starts a run. The run's nominal instant is the
    UTC date of `now` at the entry's hour and minute. It is a slot only when that instant is the
    slot's ET time, so the winter firing patches in winter and the summer firing in summer, and the
    twin returns `none`. A run whose weekday differs from the entry's, or that starts before the
    nominal instant, is not that entry's run, so it returns `none` too."""
    parts = cron.split()
    if len(parts) != 5 or not parts[0].isdigit() or not parts[1].isdigit():
        raise Refused(f"unsupported schedule entry {cron!r}: one minute and one hour only")
    nominal = now.astimezone(timezone.utc).replace(hour=int(parts[1]), minute=int(parts[0]), second=0, microsecond=0)
    local = nominal.astimezone(ET)
    if parts[4].isdigit() and nominal.isoweekday() % 7 != int(parts[4]) % 7:
        return "none", f"schedule '{cron}' names weekday {parts[4]}, but the run's date is {nominal:%a}, so it is a run for another day", False
    if now < nominal:
        return "none", f"schedule '{cron}' nominal {nominal:%a %H:%M} UTC is after the start, so this is not its run", False
    for wd, sh, sm, batch in SLOTS:
        if local.weekday() == wd and (local.hour, local.minute) == (sh, sm):
            late = (now - nominal).total_seconds() / 60.0
            why = f"schedule '{cron}' is {local:%a %H:%M} ET today, the {batch} slot; started {late:.0f} minutes after it"
            return batch, why, late > MAX_LATE_MIN
    return "none", f"schedule '{cron}' is {local:%a %H:%M} ET today, which is no slot (the other DST hour fires too)", False


DISPATCH_EARLY_MIN = 2
DISPATCH_STALE_MIN = 180


def plan_slot(now, slot):
    """The batch for a dispatch that names a slot. The name is only a hint: the clock decides.

    Reflex sends the dispatch at the slot because GitHub starts a schedule run hours late. The
    dispatch is due when `now` is no more than DISPATCH_EARLY_MIN before the slot's ET time and
    no more than DISPATCH_STALE_MIN after it. Inside that range a start later than MAX_LATE_MIN is
    `late`, and the run refuses and alerts. (A late schedule run plans `none` quietly in `main`.) Outside it nothing is due,
    so a stray dispatch signs nothing."""
    rows = [(wd, sh, sm) for wd, sh, sm, b in SLOTS if b == slot]
    if not rows:
        raise Refused(f"unknown slot {slot!r}; a dispatch names apps, platform or plex")
    wd, sh, sm = rows[0]
    local = now.astimezone(ET)
    best = None
    for d in range(-8, 2):
        day = (local + timedelta(days=d)).date()
        if day.weekday() != wd:
            continue
        nominal = datetime(day.year, day.month, day.day, sh, sm, tzinfo=ET)
        late = (local - nominal).total_seconds() / 60.0
        if best is None or abs(late) < abs(best[1]):
            best = (nominal, late)
    nominal, late = best
    if -DISPATCH_EARLY_MIN <= late <= DISPATCH_STALE_MIN:
        why = f"dispatch for {slot}: {late:.0f} minutes after its {nominal:%a %H:%M} ET slot"
        return slot, why, late > MAX_LATE_MIN
    return "none", f"dispatch for {slot} at {local:%a %H:%M} ET is not in its slot ({nominal:%a %H:%M} ET)", False


def vmids(batch, rows):
    if batch not in PATCH_BATCHES + MANUAL_BATCHES:
        raise Refused(f"'{batch}' is not a batch ({', '.join(PATCH_BATCHES + MANUAL_BATCHES)})")
    only = [str(v) for b, v, _ in rows if b == batch]
    known = [str(v) for _, v, _ in rows]
    return ",".join(only), ",".join(known)


ROWS = re.compile(r"Rows by vmid: (\{.*\})")
CHOSEN = re.compile(r"Chosen: \[([0-9, ]*)\]")
# The playbook's line, or scripts/lab-patch-window.sh's line in the same shape (PET-1260).
SUMMARY = re.compile(r"^(?:playbook apply base/patch-guests\.yml|patch window [a-z0-9-]+): (\d+) of (\d+) (?:hosts|nodes), changed=(\d+), skipped=(\d+), failed=(\d+), unreachable=(\d+) \((?:ansible )?exit (\d+)\)", re.M)
GATE = re.compile(r"GATE\|(ok|stale|skipped)\|([^\n\"]*)")


def verify(batch, rows, log):
    """A batch passes only when the playbook finished clean, a backup gate said ok on every node
    that had a chosen guest, and every guest a node chose reported. A batch guest no node chose is
    not running: it is listed in the result, never silently dropped, and Kuma alerts for it. A batch
    where no node chose any guest fails."""
    only, _ = vmids(batch, rows)
    want = {int(x) for x in only.split(",")}
    m = SUMMARY.search(log)
    if not m:
        raise Refused("no playbook summary line in the log; the run did not finish")
    hosts, expected, _c, _s, failed, unreach, rc = (int(x) for x in m.groups())
    if failed or unreach or rc or hosts != expected or expected == 0:
        raise Refused(f"playbook summary: {hosts} of {expected} hosts, failed={failed}, unreachable={unreach}, exit {rc}")
    gates = GATE.findall(log)
    if any(g[0] == "stale" for g in gates) or not any(g[0] == "ok" for g in gates):
        raise Refused(f"backup gate: {[g[0] for g in gates] or 'no gate line'}; no node proved a fresh backup")
    chosen = set()
    for blob in CHOSEN.findall(log):
        chosen |= {int(x) for x in blob.replace(" ", "").split(",") if x}
    reported = set()
    for blob in ROWS.findall(log):
        for k in re.findall(r"(?:^\{|, )(\d+): '", blob):
            reported.add(int(k))
    mine = want & chosen
    if not mine:
        raise Refused(f"batch {batch}: no node chose any of its {len(want)} guests")
    missing = sorted(mine - reported)
    if missing:
        raise Refused(f"batch {batch}: guests {missing} were chosen and did not report ({len(mine) - len(missing)} of {len(mine)} did)")
    down = sorted(want - chosen)
    return (f"batch {batch}: {len(mine)} of {len(mine)} chosen guests reported, {len(down)} not running {down}; "
            f"{hosts} of {expected} hosts clean; {len(gates)} backup gate lines")


SCHEDULE_BATCH = {"30 8 * * 6": "apps", "30 9 * * 6": "apps", "0 9 * * 6": "platform", "0 10 * * 6": "platform",
                  "30 8 * * 1": "plex", "30 9 * * 1": "plex"}


def watch(runs, now):
    """runs: [{"title": "lab-window <cron>", "conclusion": ..., "created": ISO, "patched": bool}].
    `patched` is true only when the run's "Patch the batch" step ran, so a run that planned `none`
    or never reached the nodes counts for nothing. A batch is MISSED when no run of it patched in
    the last 8 days. A run that patched and failed already sent its own alert, so it counts as
    patched here and the watch sends one message only for silence."""
    seen = {b: 0 for b in PATCH_BATCHES}
    for r in runs:
        cron = r.get("title", "").replace("lab-window ", "", 1)
        batch = SCHEDULE_BATCH.get(cron)
        if cron.startswith("dispatch ") and cron[9:] in PATCH_BATCHES:
            batch = cron[9:]
        when = parse_now(r["created"])
        if batch and r.get("patched") and r.get("conclusion") in ("success", "failure") and now - when <= timedelta(days=8):
            seen[batch] += 1
    line = f"examined {len(runs)} runs for {len(seen)} batches; "
    missed = [b for b, n in seen.items() if n == 0]
    if missed:
        raise Refused(line + "no run that patched in 8 days for: " + ", ".join(missed))
    return line + "every batch has a run that patched in the last 8 days"


def message(batch, status, detail):
    detail = re.sub(r"\s+", " ", detail)[:300]
    return f"Patch window {batch} {status}. {detail}"


def main(argv):
    try:
        cmd = argv[1] if len(argv) > 1 else ""
        now = parse_now(argv[argv.index("--now") + 1]) if "--now" in argv else parse_now("")
        if cmd == "plan":
            if "--slot" in argv:
                b, why, late = plan_slot(now, argv[argv.index("--slot") + 1])
            else:
                b, why, late = plan(now, argv[argv.index("--cron") + 1])
                if late:
                    # GitHub starts a schedule run hours late as a rule, and Reflex's dispatch is the on-time
                    # start. A late schedule run is the backup that came too late to matter, so it patches
                    # nothing and says nothing. A missed slot is caught by Reflex's miss message and the
                    # Tuesday watch. A late DISPATCH still refuses and alerts.
                    b, late = "none", False
                    why += "; too late to patch, so it does nothing quietly (the dispatch is the on-time start)"
            print(f"batch={b}")
            print(f"late={'true' if late else 'false'}")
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
