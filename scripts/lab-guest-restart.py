#!/usr/bin/env python3
"""lab-guest-restart: restart one real guest whose Kuma monitor is DOWN, and score the repair (PET-1069).

    scripts/lab-guest-restart.py check 222   # preflight only; changes nothing
    scripts/lab-guest-restart.py apply 222   # the restart; lab-action runs it only after a lab-write tap

The repair twin of lab-guest-bounce.py. The bounce is a drill for a healthy guest and refuses a DOWN
one, because a drill would hide a real fault. This script does the opposite: it runs ONLY while the
guest's own monitor has been DOWN for several beats.

ONE GUEST. REPAIR_GUESTS is the whole allowlist: VMID to its Kuma monitor. The caller passes a VMID,
never a command, and a VMID outside the table is refused. Adding a guest is a trust-boundary change.

PREFLIGHT, in order, each a refusal:
  - pve03's nightly backup window (guard.py's quiet hours);
  - the guest's Kuma monitor is missing, duplicated, in maintenance, UP (nothing to repair), or has
    fewer than DOWN_BEATS beats, all DOWN. A blip is not an outage, and a paused monitor keeps its
    last beat, so the newest beat must also be fresh;
  - SHARED_DOWN or more non-decoy monitors are down. That reads as a node or network fault, and
    restarting one guest would only add noise to it;
  - no node holds the guest, or a dead-man timer for it is already armed (the bounce shares the unit);
  - this guest was restarted in the last GAP_MINUTES, so a guest that keeps failing is a person's
    problem, not a loop. The marker is in /run on the holding node, so a node reboot or a guest that
    moves nodes clears it: that limit is accepted and written in docs/lab-villains.md. An unreadable
    marker refuses.

THE RESTART. It records the time, arms the same dead-man the bounce uses (a systemd timer on the
node that starts the guest after DEADMAN_MINUTES even if this job dies), shuts the guest down if it
is running, starts it, and stops the dead-man only after a start that exited 0 and a guest that
reads running. It then reads Kuma until two beats in a row after the start are up and the guest still
runs. The shutdown uses --forceStop, because a hung guest is the usual reason for a DOWN monitor.

It exits 0 only when the guest runs and Kuma shows its monitor up again. A guest that runs while its
monitor stays down exits 1 and says so: the restart did not repair it. The last line is the summary
lab-action.sh requires.
"""
import argparse
import importlib.util
import sys
from pathlib import Path

REPAIR_GUESTS = {"222": "bazarr"}
DOWN_BEATS = 3
SHARED_DOWN = 3
GAP_MINUTES = 30
GAP_DIR = "/run/lab-restart"


def load_bounce():
    spec = importlib.util.spec_from_file_location("bounce", Path(__file__).resolve().parent / "lab-guest-bounce.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


B = load_bounce()
G = B.G
Refused = B.Refused
Failed = B.Failed


def marker_cmd(vmid, gap_dir=GAP_DIR):
    """The remote command that reads the restart marker. Exit 7: no marker directory. Exit 8: `find` failed, so
    nothing is known. Otherwise it prints 1 for a marker younger than GAP_MINUTES and 0 for none. The `find` status
    is kept apart from the count: a pipe into `wc -l` would print 0 for a `find` that could not read the directory."""
    return (f"test -d {gap_dir} || exit 7; "
            f"out=$(find {gap_dir} -maxdepth 1 -name {vmid} -mmin -{GAP_MINUTES} -print) || exit 8; "
            'if [ -n "$out" ]; then echo 1; else echo 0; fi')


def preflight(vmid, now):
    name = REPAIR_GUESTS[vmid]
    if G.in_quiet_hours(now):
        raise Refused("quiet hours: the backup window is 02:15 to 03:30 Eastern")
    status, beats = G.read_kuma()
    _, st, bl = B.monitor(status, beats, name)
    ordered = sorted(bl, key=lambda b: b.get("time", ""))
    newest = B.beat_time(ordered[-1])
    if newest is None:
        raise Refused(f"cannot read the time of {name}'s newest Kuma beat")
    age = (now - newest).total_seconds()
    if age > B.FRESH_SECONDS or age < -B.FRESH_SECONDS:
        raise Refused(f"{name}'s newest Kuma beat is {int(age)} s old (limit {B.FRESH_SECONDS} s); is the monitor paused?")
    if st == 3:
        raise Refused(f"{name} is in a Kuma maintenance window; it is not a fault")
    if st == 1:
        raise Refused(f"{name} is up in Kuma, so there is nothing to repair")
    last = ordered[-DOWN_BEATS:]
    if len(last) < DOWN_BEATS or any(b.get("status") != 0 for b in last):
        raise Refused(f"{name} has not been down for {DOWN_BEATS} beats in a row; a blip is not an outage")
    read, real, down = G.kuma_down(status, beats)
    if read == 0:
        raise Refused("Kuma returned no monitors, so nothing was examined")
    if len(down) >= SHARED_DOWN:
        raise Refused(f"{len(down)} of {real} non-decoy monitors are down ({', '.join(down)}): a shared cause, so one guest is not restarted")
    node = None
    for n in B.NODES:
        p = B.ssh(n, f"pct status {vmid}", check=False)
        if p.returncode == 0 and ("status: running" in p.stdout or "status: stopped" in p.stdout):
            node = n
            break
    if not node:
        raise Refused(f"no node holds CT {vmid}")
    if B.ssh(node, f"systemctl is-active --quiet lab-bounce-{vmid}.timer", check=False).returncode == 0:
        raise Refused(f"a dead-man timer for {vmid} is already armed on {node}")
    # Fail closed: only a clear "0" (or no marker directory at all, exit 7) means no recent restart. A dropped
    # ssh, a find error or any other output refuses, so an unreadable marker never reads as "not restarted".
    recent = B.ssh(node, marker_cmd(vmid), check=False)
    seen = recent.stdout.strip()
    if recent.returncode == 7:
        pass
    elif recent.returncode != 0 or seen not in ("0", "1"):
        raise Refused(f"could not read the restart marker on {node} (exit {recent.returncode}), so I cannot tell whether {name} was just restarted")
    elif seen == "1":
        raise Refused(f"{name} was restarted in the last {GAP_MINUTES} minutes; a guest that fails again needs a person")
    print(f"lab-guest-restart: preflight ok: {vmid} {name} on {node}; Kuma read {read} monitors, {real} non-decoy, "
          f"{len(down)} down, {name} down for {DOWN_BEATS}+ beats")
    return node, name


def restart(vmid, node, name):
    """Past the preflight the guest may be touched, so every failure reads the live state back."""
    try:
        B.ssh(node, f"mkdir -p {GAP_DIR} && touch {GAP_DIR}/{vmid}")
        B.ssh(node, f"systemd-run --collect --unit lab-bounce-{vmid} --timer-property=AccuracySec=1s "
                    f"--on-active={B.DEADMAN_MINUTES}min /usr/sbin/pct start {vmid}")
        print(f"lab-guest-restart: armed lab-bounce-{vmid}.timer on {node}: starts {vmid} in {B.DEADMAN_MINUTES} min if this job dies")
        return stop_start_and_score(vmid, node, name)
    except Exception as e:  # noqa: BLE001 -- every failure past the preflight reports the live state
        raise Failed(f"{type(e).__name__}: {e}", B.safe_state(node, vmid)) from e


def stop_start_and_score(vmid, node, name):
    now_state = B.ssh(node, f"pct status {vmid}", check=False).stdout
    if "status: running" in now_state:
        # --forceStop: a hung guest is the usual reason for a DOWN monitor, and a plain shutdown would leave it hung.
        B.ssh(node, f"pct shutdown {vmid} --timeout 60 --forceStop 1")
        print(f"lab-guest-restart: shut down {vmid}")
    start = B.ssh(node, f"pct start {vmid}", check=False)
    status = B.ssh(node, f"pct status {vmid}", check=False)
    if start.returncode == 0 and "status: running" in status.stdout:
        stop = B.ssh(node, f"systemctl stop lab-bounce-{vmid}.timer", check=False)
        left = B.ssh(node, f"systemctl is-active --quiet lab-bounce-{vmid}.timer", check=False)
        if stop.returncode != 0 or left.returncode not in (3, 4):
            raise Refused(f"the dead-man did not stop (stop exited {stop.returncode}, is-active exited {left.returncode}); "
                          f"it will start {vmid} again when it fires")
    else:
        print(f"lab-guest-restart: pct start {vmid} exited {start.returncode}; the timer stays armed", file=sys.stderr)
        raise Refused(f"pct start {vmid} did not start the guest; the dead-man stays armed")
    start_at = B.stamp()
    print(f"lab-guest-restart: started {vmid} at {start_at}")
    deadline = B.time.monotonic() + B.UP_WAIT_SECONDS
    since = start_at.replace("T", " ").rstrip("Z")
    while True:
        kstatus, kbeats = G.read_kuma()
        _, st, bl = B.monitor(kstatus, kbeats, name)
        # Two up beats after the start, then the guest still running: one beat is not a repair, and a guest
        # that comes up and falls over again must not report green.
        after = [b for b in bl if b.get("time", "") > since]
        if st == 1 and len(after) >= 2 and all(b.get("status") == 1 for b in after[-2:]):
            if "status: running" in B.ssh(node, f"pct status {vmid}", check=False).stdout:
                return start_at, True
        if B.time.monotonic() > deadline:
            return start_at, False
        B.time.sleep(B.POLL_SECONDS)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["check", "apply"])
    ap.add_argument("vmid")
    a = ap.parse_args(argv)
    if a.vmid not in REPAIR_GUESTS:
        print(f"lab-guest-restart: REFUSED: {a.vmid} is not in the table ({', '.join(REPAIR_GUESTS)})", file=sys.stderr)
        return 2
    try:
        node, name = preflight(a.vmid, B.utcnow())
        if a.mode == "check":
            print(f"restart check {a.vmid} {name}: preflight ok; nothing changed")
            return 0
        start_at, up = restart(a.vmid, node, name)
    except Failed as e:
        print(f"lab-guest-restart: FAILED during the restart: {e}", file=sys.stderr)
        print(f"restart {a.mode} {a.vmid}: failed; {e.state}")
        return 1
    except Refused as e:
        print(f"lab-guest-restart: REFUSED: {e}", file=sys.stderr)
        print(f"restart {a.mode} {a.vmid}: refused, nothing changed")
        return 1
    except Exception as e:  # noqa: BLE001 -- the preflight only reads, so nothing changed
        print(f"lab-guest-restart: FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        print(f"restart {a.mode} {a.vmid}: failed in the preflight, nothing changed")
        return 1
    if not up:
        print(f"restart apply {a.vmid} {name}: started {start_at}, but Kuma still shows it down after {B.UP_WAIT_SECONDS} s; the restart did not repair it")
        return 1
    print(f"restart apply {a.vmid} {name}: started {start_at}, Kuma shows it up again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
