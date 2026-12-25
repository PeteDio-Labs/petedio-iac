#!/usr/bin/env python3
"""restart-down-units: on one Proxmox node, start a listed service that is down (PET-1356).

    python3 restart-down-units.py check   # says what it would restart; changes nothing
    python3 restart-down-units.py apply   # restarts those, then reads each again

base/restart-down-units.yml runs it on every node. ROWS is the whole list, and it takes no other
input. A unit restarts only when its container runs here, the unit is enabled and it is inactive or
failed or stuck activating. A running unit is never restarted, and a disabled unit stays off. Vault, Postgres, MinIO,
Kafka and ClickHouse are left off, because a person should read why a data service stopped.

It exits 1 when a read fails, or when a restarted unit does not come back active.
"""
import subprocess
import sys
import time

ROWS = [
    ("225", "barrier"),
    ("236", "plexmediaserver"),
    ("237", "pete-bot"), ("237", "lab-agent"), ("237", "llm-gateway"), ("237", "mtrace"),
    ("240", "prometheus"), ("240", "grafana-server"), ("240", "loki"),
    ("246", "ollama"), ("246", "whisper"),
    ("252", "ollama"),
    ("253", "hippocampus"),
    ("254", "medulla"),
]
WAIT_SECONDS = 30


def run(argv, timeout=90):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 124, ""
    return p.returncode, p.stdout.strip()


def clean(v):
    return "".join(c for c in v if c.isalnum() or c in "-_")[:20]


def state(vmid, verb, unit):
    return run(["pct", "exec", vmid, "--", "systemctl", verb, unit])


def main(argv):
    if argv not in (["check"], ["apply"]):
        print("REFUSED: restart-down-units takes check or apply.", file=sys.stderr)
        return 2
    apply = argv == ["apply"]
    rc, out = run(["pct", "list"])
    if rc != 0 or not out:
        print("FAILED: pct list exited %d, so no unit was read." % rc, file=sys.stderr)
        return 1
    rows = [ln.split() for ln in out.splitlines()[1:]]
    running = {f[0] for f in rows if f[1:2] == ["running"]}
    stopped = sorted({v for v, _ in ROWS} & {f[0] for f in rows if f[1:2] == ["stopped"]})
    for vmid in stopped:
        print("ct %s: stopped, so its units were not read" % vmid)
    here = [(v, u) for v, u in ROWS if v in running]
    down, unread = [], 0
    for vmid, unit in here:
        _, enabled = state(vmid, "is-enabled", unit)
        _, active = state(vmid, "is-active", unit)
        enabled, active = clean(enabled), clean(active)
        print("ct %s %s: enabled=%s active=%s" % (vmid, unit, enabled or "unread", active or "unread"))
        if not active or not enabled:
            unread += 1
        elif enabled == "enabled" and active in ("inactive", "failed", "activating"):
            down.append((vmid, unit))
    bad = restarted = 0
    for vmid, unit in down:
        if not apply:
            print("ct %s %s: would restart" % (vmid, unit))
            continue
        state(vmid, "restart", unit)
        active = ""
        for _ in range(WAIT_SECONDS // 5):
            time.sleep(5)
            _, active = state(vmid, "is-active", unit)
            if active == "active":
                break
        restarted += 1
        bad += active != "active"
        print("ct %s %s: restarted, now %s" % (vmid, unit, clean(active) or "unread"))
    print("units: read %d of %d listed on this node, %d guests stopped, %d unread, %d down, %d restarted, %d still down" % (
        len(here), len(ROWS), len(stopped), unread, len(down), restarted, bad))
    return 1 if bad or unread else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
