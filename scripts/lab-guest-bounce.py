#!/usr/bin/env python3
"""lab-guest-bounce: stop one real guest for about a minute, start it, and score Kuma (PET-954).

    scripts/lab-guest-bounce.py check 222   # preflight only; changes nothing
    scripts/lab-guest-bounce.py apply 222   # the bounce; lab-action runs it only after a lab-write tap

The gentle real-service test after Lab Villains round 1. A reboot is shorter than Kuma's 20-second
check, so the guest stays down for HOLD_SECONDS, long enough for Kuma to record it.

ONE GUEST. GUESTS is the whole allowlist: VMID to its Kuma monitor. The caller passes a VMID, never
a command, and a VMID outside the table is refused.

PREFLIGHT, in order, each a refusal:
  - pve03's nightly backup window (guard.py's quiet hours);
  - the guest's own Kuma monitor is missing, not up, or in maintenance (a muted monitor cannot
    score the test, and a maintenance window may be patching the guest);
  - any other non-decoy Kuma monitor is down, so a real outage is never hidden;
  - no node reports the guest running, or a bounce timer for it is already armed.

THE BOUNCE. It arms a systemd timer on the guest's node first, which starts the guest after
DEADMAN_MINUTES even if this job dies. Then `pct shutdown`, the hold, `pct start`, and the timer is
stopped. It reads Kuma until the monitor is up again, and reports whether Kuma saw it down.

It exits 0 only when the guest is running again and Kuma shows its monitor up. The last line is the
summary lab-action.sh requires.
"""
import argparse
import importlib.util
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

GUESTS = {"222": "bazarr"}
NODES = ("192.168.50.10", "192.168.50.11", "192.168.50.12")
HOLD_SECONDS = 75
DEADMAN_MINUTES = 10
UP_WAIT_SECONDS = 300
POLL_SECONDS = 10
FRESH_SECONDS = 120


def load_guard():
    spec = importlib.util.spec_from_file_location("guard", Path(__file__).resolve().parent / "villain" / "guard.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


G = load_guard()
Refused = G.Refused


class Failed(Exception):
    """A failure past the preflight: the guest may have been touched. Carries the live state."""

    def __init__(self, why, state):
        super().__init__(why)
        self.state = state


def ssh(node, cmd, check=True):
    p = subprocess.run(["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", node, cmd],
                       capture_output=True, text=True, timeout=180)
    if check and p.returncode != 0:
        raise Refused(f"`{cmd}` on {node} exited {p.returncode}")
    return p


def utcnow():
    return datetime.now(timezone.utc)


def beat_time(b):
    """Kuma 1.23 stores beat times in UTC as 'YYYY-MM-DD HH:MM:SS[.mmm]'. None if unreadable."""
    try:
        return datetime.strptime(b.get("time", "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def monitor(status, beats, name):
    """Return (id, last status, beats) of the monitor called name, or raise Refused."""
    ids = [str(m["id"]) for g in status.get("publicGroupList", []) for m in g.get("monitorList", [])
           if m.get("name") == name]
    if len(ids) != 1:
        raise Refused(f"Kuma has {len(ids)} monitors named {name}, so the test cannot be scored")
    bl = beats.get("heartbeatList", {}).get(ids[0]) or []
    if not bl:
        raise Refused(f"Kuma has no beats for {name}")
    last = max(bl, key=lambda b: b.get("time", ""))
    return ids[0], last.get("status"), bl


def preflight(vmid, now):
    name = GUESTS[vmid]
    if G.in_quiet_hours(now):
        raise Refused("quiet hours: the backup window is 02:15 to 03:30 Eastern")
    status, beats = G.read_kuma()
    _, st, bl = monitor(status, beats, name)
    # A paused monitor keeps its last beat, so an old "up" proves nothing and could not score the
    # test. The newest beat must be recent: Kuma checks every 20 s.
    newest = beat_time(max(bl, key=lambda b: b.get("time", "")))
    if newest is None:
        raise Refused(f"cannot read the time of {name}'s newest Kuma beat")
    age = (now - newest).total_seconds()
    if age > FRESH_SECONDS or age < -FRESH_SECONDS:
        raise Refused(f"{name}'s newest Kuma beat is {int(age)} s old (limit {FRESH_SECONDS} s); "
                      "is the monitor paused?")
    if st == 3:
        raise Refused(f"{name} is in a Kuma maintenance window; run after it ends")
    if st != 1:
        raise Refused(f"{name} is not up in Kuma (status {st}); a bounce would hide a real fault")
    read, real, down = G.kuma_down(status, beats)
    if read == 0:
        raise Refused("Kuma returned no monitors, so nothing was examined")
    if down:
        raise Refused(f"{len(down)} of {real} non-decoy monitors are down: {', '.join(down)}")
    node = None
    for n in NODES:
        p = ssh(n, f"pct status {vmid}", check=False)
        if p.returncode == 0 and "status: running" in p.stdout:
            node = n
            break
    if not node:
        raise Refused(f"no node reports CT {vmid} running")
    if ssh(node, f"systemctl is-active --quiet lab-bounce-{vmid}.timer", check=False).returncode == 0:
        raise Refused(f"a bounce timer for {vmid} is already armed on {node}")
    print(f"lab-guest-bounce: preflight ok: {vmid} {name} running on {node}; Kuma read {read} monitors, "
          f"{real} non-decoy, 0 down, {name} up")
    return node, name


def stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_state(node, vmid):
    """Read the guest and the dead-man without ever raising: yes, no or unknown for each."""
    def ask(cmd, judge):
        try:
            p = ssh(node, cmd, check=False)
        except Exception:  # noqa: BLE001 -- a hung or dropped ssh is "unknown", never a crash
            return "unknown"
        return judge(p)

    def guest(p):
        if p.returncode != 0:
            return "unknown"  # ssh exits 255 on a dropped connection; that is not "stopped"
        if "status: running" in p.stdout:
            return "yes"
        return "no" if "status: stopped" in p.stdout else "unknown"

    def timer(p):
        # is-active: 0 active, 3 inactive, 4 no such unit; anything else (255 from ssh) is unknown.
        return {0: "yes", 3: "no", 4: "no"}.get(p.returncode, "unknown")

    running = ask(f"pct status {vmid}", guest)
    armed = ask(f"systemctl is-active --quiet lab-bounce-{vmid}.timer", timer)
    return f"guest running: {running}; dead-man armed: {armed}"


def bounce(vmid, node, name):
    # Everything from the arm on runs inside one guard: systemd-run can exit non-zero after it made
    # the timer, so any failure here reads the live state back instead of claiming nothing changed.
    try:
        ssh(node, f"systemd-run --collect --unit lab-bounce-{vmid} --timer-property=AccuracySec=1s "
                  f"--on-active={DEADMAN_MINUTES}min /usr/sbin/pct start {vmid}")
        print(f"lab-guest-bounce: armed lab-bounce-{vmid}.timer on {node}: starts {vmid} in {DEADMAN_MINUTES} min if this job dies")
        return hold_and_start(vmid, node, name)
    except Exception as e:  # noqa: BLE001 -- every failure past the preflight reports the live state
        raise Failed(f"{type(e).__name__}: {e}", safe_state(node, vmid)) from e


def hold_and_start(vmid, node, name):
    down_at = stamp()
    try:
        ssh(node, f"pct shutdown {vmid} --timeout 60")
        print(f"lab-guest-bounce: shut down {vmid} at {down_at}; holding {HOLD_SECONDS} s")
        time.sleep(HOLD_SECONDS)
    finally:
        start = ssh(node, f"pct start {vmid}", check=False)
        status = ssh(node, f"pct status {vmid}", check=False)
        # Disarm only after a start that ran and a guest that reads running. "already running" can
        # mean a shutdown that timed out and is still finishing, so the dead-man stays armed; a late
        # fire on a running guest does nothing.
        if start.returncode == 0 and "status: running" in status.stdout:
            stop = ssh(node, f"systemctl stop lab-bounce-{vmid}.timer", check=False)
            left = ssh(node, f"systemctl is-active --quiet lab-bounce-{vmid}.timer", check=False)
            if stop.returncode != 0 or left.returncode not in (3, 4):
                raise Refused(f"the dead-man did not stop (stop exited {stop.returncode}, "
                              f"is-active exited {left.returncode}); it will start {vmid} again when it fires")
            disarmed = True
        else:
            print(f"lab-guest-bounce: pct start {vmid} exited {start.returncode}; the timer stays armed", file=sys.stderr)
            disarmed = False
    if not disarmed:
        raise Refused(f"pct start {vmid} did not start the guest; the dead-man stays armed")
    start_at = stamp()
    print(f"lab-guest-bounce: started {vmid} at {start_at}")
    deadline = time.monotonic() + UP_WAIT_SECONDS
    while True:
        status, beats = G.read_kuma()
        _, st, bl = monitor(status, beats, name)
        if st == 1 and max(b.get("time", "") for b in bl) > start_at.replace("T", " ").rstrip("Z"):
            break
        if time.monotonic() > deadline:
            raise Refused(f"{name} was not up in Kuma {UP_WAIT_SECONDS} s after the start")
        time.sleep(POLL_SECONDS)
    since = down_at.replace("T", " ").rstrip("Z")
    saw = any(b.get("status") == 0 and b.get("time", "") >= since for b in bl)
    running = ssh(node, f"pct status {vmid}", check=False)
    if "status: running" not in running.stdout:
        raise Refused(f"CT {vmid} is not running after the start")
    return down_at, start_at, saw


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["check", "apply"])
    ap.add_argument("vmid")
    a = ap.parse_args(argv)
    if a.vmid not in GUESTS:
        print(f"lab-guest-bounce: REFUSED: {a.vmid} is not in the table ({', '.join(GUESTS)})", file=sys.stderr)
        return 2
    try:
        node, name = preflight(a.vmid, utcnow())
        if a.mode == "check":
            print(f"bounce check {a.vmid} {name}: preflight ok; nothing changed")
            return 0
        down_at, start_at, saw = bounce(a.vmid, node, name)
    except Failed as e:
        print(f"lab-guest-bounce: FAILED during the bounce: {e}", file=sys.stderr)
        print(f"bounce {a.mode} {a.vmid}: failed; {e.state}")
        return 1
    except Refused as e:
        print(f"lab-guest-bounce: REFUSED: {e}", file=sys.stderr)
        print(f"bounce {a.mode} {a.vmid}: refused, nothing changed")
        return 1
    except Exception as e:  # noqa: BLE001 -- the preflight only reads, so nothing changed
        print(f"lab-guest-bounce: FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        print(f"bounce {a.mode} {a.vmid}: failed in the preflight, nothing changed")
        return 1
    print(f"bounce apply {a.vmid} {name}: down {down_at}, started {start_at}, Kuma saw it down: {'yes' if saw else 'no'}, up again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
