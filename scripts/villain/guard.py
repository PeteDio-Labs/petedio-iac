#!/usr/bin/env python3
"""Lab Villains guard (PET-954): choose victims, or refuse, and change nothing.

    scripts/villain/guard.py check joker  [--seed N]
    scripts/villain/guard.py check thanos [--group GROUP] [--seed N]
    scripts/villain/guard.py check reverse-flash [--seed N]
    scripts/villain/guard.py check clock-king [--seed N]
    scripts/villain/guard.py check duo [--seed N]            # both, one strike ID
    scripts/villain/guard.py check bane [--seed N]
    scripts/villain/guard.py check ultron [--seed N]
    scripts/villain/guard.py undo-list [--group GROUP]
    scripts/villain/guard.py switch
    scripts/villain/guard.py preflight

Add --json to print one JSON object instead of text. `undo-list` prints every usable decoy, so an
undo run knows what to put back. It has no quiet-hours refusal, because an undo is always safe.

Each villain works in his own universe, which is a group in targets.txt: Joker in `dc`, Thanos in
`marvel`. Joker picks one target there. Thanos snaps half of it. --group overrides the universe.

It reads scripts/villain/targets.txt and prints what it examined and what it picked. It never
touches a host. The strike playbooks call it first and act only on the victims it prints.

THE KILL SWITCH is the repository variable VILLAINS_ENABLED on PeteDio-Labs/petedio-iac. Pedro
sets it in the GitHub web UI; the striker does not pass it. `switch` exits 0 only when it reads
exactly `true`. A missing variable is off. A failed read is a refusal, never an on. The strike
play reads it before the strike and every 30 seconds during the hold, so turning it off ends the
hold and runs the undo.

`preflight` refuses unless the switch is on AND Uptime Kuma shows no non-decoy monitor down. A
strike during a real outage would hide it. It prints how many monitors it read, and a read of zero
monitors is a refusal.

`switch` and `preflight` read GitHub and Kuma. They still change nothing.

Refusals exit non-zero. An empty allowlist is a refusal, not a clean result.
"""
import argparse
import json
import os
import random
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TARGETS = HERE / "targets.txt"

# Tiers a villain may hit. Widening this list is a trust-boundary change.
TIERS_ALLOWED = {"decoy"}

# Never hit, even when listed: Vault, Authentik, cloudflared, MinIO, runners, pete-bot,
# Prometheus, Plane shim, Ollama, claude-247, codex-248 and the decoy gateway 214. Checked against vault/Hosts/hosts-inventory.md.
DENY_VMIDS = {112, 119, 214, 221, 223, 232, 233, 235, 237, 240, 245, 246, 247, 248}

# pve03's backup job stops guests around 02:45 Eastern.
QUIET_START, QUIET_END = (2, 15), (3, 30)
TZ = ZoneInfo("America/New_York")

UNIVERSE = {"joker": "dc", "thanos": "marvel", "reverse-flash": "dc", "clock-king": "dc", "duo": "dc",
            "bane": "dc", "ultron": "marvel"}
GROUPS = set(UNIVERSE.values())

SWITCH_REPO = "PeteDio-Labs/petedio-iac"
SWITCH_VAR = "VILLAINS_ENABLED"
KUMA = "http://192.168.50.4:3001"
KUMA_SLUG = "fault-study"
# Kuma beat status: 0 down, 1 up, 2 pending, 3 maintenance. Pending counts as down here.
KUMA_NOT_DOWN = {1, 3}
JOKER_FAULTS = ("stop", "restart", "kill-service")
# The duo tests the maintenance windows (scripts/lab-window.py). Both work on decoys, hold, then undo.
#  Reverse-Flash breaks a decoy in the middle of a window. `broken-apt` makes its package manager
#  fail, so the batch must stop and send one alert. `leave-down` stops it, so it must still be
#  down when its Kuma window ends and alert.
#  Clock King attacks time. `slow-apt` points apt at a proxy that never answers, with a 10 minute
#  timeout, so the patch hangs. `hold-lock` holds the package lock past the window. Either way the
#  patch must time out and not hang the next batch. A container shares the node's clock, so a
#  skewed clock is not a fault a decoy can carry. The schedule itself is not a decoy and is never touched: the
#  missed-window watch is proven offline by scripts/test-lab-window.py.
REVERSE_FLASH_FAULTS = ("broken-apt", "leave-down")
CLOCK_KING_FAULTS = ("slow-apt", "hold-lock")
# Round 2 (Pedro, 2026-12-15). Each hits one decoy; the decoy's own limits cap the harm.
#  Bane is load. `cpu-burn` spins the decoy's one core; `mem-squeeze` holds 200 of its 256 MiB.
#  Ultron is exhaustion. `disk-fill` fills the decoy's 2 GB disk image (villain-strike refuses a
#  bigger image, a mount point, or a node with under 20 GB free beyond it); `mem-exhaust` allocates
#  past the 256 MiB limit again and again, so the container's OOM killer keeps firing.
BANE_FAULTS = ("cpu-burn", "mem-squeeze")
ULTRON_FAULTS = ("disk-fill", "mem-exhaust")
SINGLE_FAULTS = {"joker": JOKER_FAULTS, "reverse-flash": REVERSE_FLASH_FAULTS, "clock-king": CLOCK_KING_FAULTS,
                 "bane": BANE_FAULTS, "ultron": ULTRON_FAULTS}


class Refused(Exception):
    pass


# lab-action.yml reads the variable at job start through the `vars` context, because the job's
# token cannot read variables through the API, and lab-playbook.sh passes it here with the marker
# LAB_ACTION_VILLAIN=1. The snapshot counts only with that marker, so a stray export on a host
# does not replace the API read. A snapshot cannot change during a hold, so in that workflow the way
# to end a hold early is to cancel the run: the job then stops the play and undoes.
SNAPSHOT_ENV = "VILLAINS_SWITCH_SNAPSHOT"
SNAPSHOT_MARKER = "LAB_ACTION_VILLAIN"


def use_snapshot():
    return os.environ.get(SNAPSHOT_MARKER) == "1" and SNAPSHOT_ENV in os.environ


def read_switch():
    """Return the switch's raw value, '' when the variable does not exist. Raise Refused on a failed read."""
    if use_snapshot():
        return os.environ[SNAPSHOT_ENV].strip()
    try:
        p = subprocess.run(["gh", "api", f"repos/{SWITCH_REPO}/actions/variables/{SWITCH_VAR}", "--jq", ".value"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"could not read {SWITCH_VAR}: {e}")
    if p.returncode != 0:
        if "HTTP 404" in p.stderr or "Not Found" in p.stderr:
            return ""
        raise Refused(f"could not read {SWITCH_VAR}: gh exited {p.returncode}")
    return p.stdout.strip()


def switch_source():
    return "the job-start snapshot" if use_snapshot() else "the GitHub API"


def switch_on():
    value = read_switch()
    return value == "true", value or "(not set)"


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=15) as r:  # noqa: S310 (fixed LAN URL)
        return json.load(r)


def read_kuma():
    try:
        status = fetch_json(f"{KUMA}/api/status-page/{KUMA_SLUG}")
        beats = fetch_json(f"{KUMA}/api/status-page/heartbeat/{KUMA_SLUG}")
    except Exception as e:  # a failed read is a refusal, never a clean result
        raise Refused(f"could not read Kuma: {e}")
    return status, beats


def kuma_down(status, beats):
    """Return (monitors read, non-decoy monitors examined, names of non-decoy monitors down)."""
    names = {}
    for g in status.get("publicGroupList", []):
        for m in g.get("monitorList", []):
            names[str(m["id"])] = m.get("name", str(m["id"]))
    lists = beats.get("heartbeatList", {})
    real = {i: n for i, n in names.items() if not n.startswith("decoy-")}
    down = []
    for i, n in sorted(real.items(), key=lambda kv: kv[1]):
        bl = lists.get(i) or []
        if not bl:
            down.append(f"{n} (no beats)")
            continue
        last = max(bl, key=lambda b: b.get("time", ""))
        if last.get("status") not in KUMA_NOT_DOWN:
            down.append(n)
    return len(names), len(real), down


def read_targets(path):
    rows, lines = [], 0
    for raw in Path(path).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        lines += 1
        parts = line.split()
        if len(parts) != 5 or not parts[1].isdigit():
            raise Refused(f"malformed targets line: {raw!r}")
        group, vmid, name, node, tier = parts
        rows.append({"group": group, "vmid": int(vmid), "name": name, "node": node, "tier": tier})
    return rows


def usable(rows):
    ok, denied = [], []
    for r in rows:
        if r["vmid"] in DENY_VMIDS:
            denied.append((r, "vmid on the denylist"))
        elif r["tier"] not in TIERS_ALLOWED:
            denied.append((r, f"tier {r['tier']} not allowed"))
        else:
            ok.append(r)
    return ok, denied


def in_quiet_hours(now):
    hm = (now.astimezone(TZ).hour, now.astimezone(TZ).minute)
    return QUIET_START <= hm < QUIET_END


def pick(villain, rows, group, seed):
    rng = random.Random(seed)
    group = group or UNIVERSE[villain]
    ok, denied = usable(rows)
    if not ok:
        raise Refused(f"no usable targets: read {len(rows)}, denied {len(denied)}")
    if villain == "duo":
        ok = [r for r in ok if r["group"] == group]
        if len(ok) < 2:
            raise Refused(f"the duo needs 2 usable decoys in {group!r}, found {len(ok)}")
        flash, king = rng.sample(ok, 2)
        return [dict(flash, fault=rng.choice(REVERSE_FLASH_FAULTS), villain="reverse-flash"),
                dict(king, fault=rng.choice(CLOCK_KING_FAULTS), villain="clock-king")], denied
    if villain in SINGLE_FAULTS:
        ok = [r for r in ok if r["group"] == group]
        if not ok:
            raise Refused(f"no usable targets in {group!r}")
        victim = rng.choice(ok)
        return [dict(victim, fault=rng.choice(SINGLE_FAULTS[villain]))], denied
    members = [r for r in ok if r["group"] == group]
    scope = f"universe {group!r}"
    if len(members) < 2:
        raise Refused(f"{scope} has {len(members)} usable members; Thanos needs 2 or more")
    k = len(members) // 2  # half, rounded down; never the last member
    return [dict(v, fault="stop") for v in rng.sample(members, k)], denied


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=["check", "undo-list", "switch", "preflight"])
    ap.add_argument("villain", nargs="?", choices=sorted(UNIVERSE))
    ap.add_argument("--group")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--targets", default=str(TARGETS))
    ap.add_argument("--now", help="ISO time, for tests")
    a = ap.parse_args(argv)
    seed = a.seed if a.seed is not None else random.SystemRandom().randrange(2**32)
    now = datetime.fromisoformat(a.now) if a.now else datetime.now(TZ)
    if (a.mode == "check") != bool(a.villain):
        ap.error("check needs a villain; the other modes take none")
    if a.group is not None and a.group not in GROUPS:
        ap.error(f"--group must be one of {sorted(GROUPS)}")
    if a.mode == "switch":
        try:
            on, value = switch_on()
        except Refused as e:
            print(f"villain-guard: REFUSED: {e}", file=sys.stderr)
            return 1
        print(f"villain-guard: read {SWITCH_VAR}={value} from {switch_source()}: kill switch {'ON' if on else 'OFF'}")
        return 0 if on else 1
    if a.mode == "preflight":
        try:
            on, value = switch_on()
            if not on:
                raise Refused(f"kill switch is off: {SWITCH_VAR}={value}. Pedro turns it on in the GitHub web UI")
            if in_quiet_hours(now):
                raise Refused("quiet hours: the backup window is 02:15 to 03:30 Eastern")
            read, examined, down = kuma_down(*read_kuma())
            if read == 0 or examined == 0:
                raise Refused(f"Kuma read {read} monitors, {examined} non-decoy: nothing was examined")
            if down:
                raise Refused(f"{len(down)} of {examined} non-decoy Kuma monitors are down: {', '.join(down)}")
        except Refused as e:
            print(f"villain-guard: REFUSED: {e}", file=sys.stderr)
            return 1
        print(f"villain-guard: preflight ok: {SWITCH_VAR}=true from {switch_source()}; Kuma read {read} monitors, "
              f"{examined} non-decoy, 0 down")
        return 0
    if a.mode == "undo-list":
        try:
            rows = read_targets(a.targets)
            ok, denied = usable(rows)
            ok = [r for r in ok if not a.group or r["group"] == a.group]
            if not ok:
                raise Refused(f"no usable targets: read {len(rows)}, denied {len(denied)}")
        except Refused as e:
            print(f"villain-guard: REFUSED: {e}", file=sys.stderr)
            return 1
        if a.json:
            print(json.dumps({"read": len(rows), "denied": len(denied), "victims": ok}))
        else:
            print(f"villain-guard: read {len(rows)} targets; denied {len(denied)}; undo covers {len(ok)}")
            for v in ok:
                print(f"  decoy {v['vmid']} {v['name']} on {v['node']} group {v['group']}")
        return 0
    try:
        rows = read_targets(a.targets)
        if in_quiet_hours(now):
            raise Refused("quiet hours: the backup window is 02:15 to 03:30 Eastern")
        victims, denied = pick(a.villain, rows, a.group, seed)
    except Refused as e:
        print(f"villain-guard: REFUSED: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps({"read": len(rows), "denied": len(denied), "seed": seed,
                          "group": a.group or UNIVERSE[a.villain], "victims": victims}))
        return 0
    print(f"villain-guard: read {len(rows)} targets; denied {len(denied)}; picked {len(victims)}; seed {seed}")
    if a.villain == "duo":
        print(f"  strike id duo-{now:%Y%m%d-%H%M}-{seed}: one ID for both strikes, so one change ID covers them")
    for v in victims:
        print(f"  victim {v['vmid']} {v['name']} on {v['node']} group {v['group']} fault {v['fault']}")
    print(f"  kill switch: not read here; `guard.py preflight` reads {SWITCH_VAR} before a strike")
    print("  dry run: nothing was touched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
