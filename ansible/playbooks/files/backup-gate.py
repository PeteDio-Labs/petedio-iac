#!/usr/bin/env python3
"""Backup gate for a maintenance window (read-only).

    python3 backup-gate.py <node> <max_age_hours> <vmid,vmid,...> [<exempt,vmid,...>] [now_epoch] [<vmid:hours,...>]

Run on a Proxmox node. It lists the node's backup storages and the backup archives in each, with
`pvesh get` only, and reads each guest's newest archive time. A multi-guest vzdump job (`--all`)
leaves no per-guest task id, so the archives are the per-guest evidence. Every chosen guest needs
an archive no older than the limit. Exempt VMIDs are not in the node's job and have their own
snapshot or are rebuilt from git. A guest in a weekly job (244) takes its own limit from the
last argument, `vmid:hours`, so a 30 hour limit does not refuse a guest whose job runs once a week. A guest with no archive is stale, never ok. Prints one line,
`GATE|ok|...` or `GATE|stale|...`, and exits 0 only for ok.
"""
import json
import subprocess
import sys
import time


def pvesh(path, *extra):
    out = subprocess.run(["pvesh", "get", path, *extra, "--output-format", "json"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def read_archives(node):
    """Every backup archive on every active backup storage of the node: [{"vmid", "ctime", "volid"}]."""
    entries, storages = [], 0
    for st in pvesh(f"/nodes/{node}/storage", "--content", "backup"):
        if not st.get("active", 1) or not st.get("enabled", 1):
            continue
        storages += 1
        entries += pvesh(f"/nodes/{node}/storage/{st['storage']}/content", "--content", "backup")
    return entries, storages


def judge(entries, storages, max_age_h, vmids, exempt, now, limits=None):
    limits = limits or {}
    newest = {}
    for e in entries:
        if e.get("vmid") is not None and e.get("ctime"):
            v = int(e["vmid"])
            newest[v] = max(newest.get(v, 0), int(e["ctime"]))
    if not vmids:
        return False, "GATE|stale|no guest was chosen, so there is nothing to gate"
    if storages == 0:
        return False, "GATE|stale|no active backup storage was read, so no backup can be proved"
    missing, old = [], []
    for v in vmids:
        if v in exempt:
            continue
        if v not in newest:
            missing.append(v)
        elif (now - newest[v]) / 3600.0 > limits.get(v, max_age_h):
            old.append((v, round((now - newest[v]) / 3600.0, 1)))
    checked = [v for v in vmids if v not in exempt]
    seen = f"read {len(entries)} archives on {storages} storages"
    if missing or old:
        return False, f"GATE|stale|no archive for {missing}; older than their limit ({max_age_h}h unless set per guest): {old}; checked {len(checked)} guests, {seen}"
    return True, f"GATE|ok|{len(checked)} guests each have an archive under {max_age_h}h ({len(vmids) - len(checked)} exempt), {seen}"


def limits_from(csv):
    """Parse "244:192,101:48" into {244: 192.0, 101: 48.0}."""
    out = {}
    for part in csv.split(","):
        if part.strip():
            v, h = part.split(":")
            out[int(v)] = float(h)
    return out


def ints(csv):
    return [int(x) for x in csv.split(",") if x.strip()]


def main(argv, reader=read_archives):
    if len(argv) < 4:
        print("GATE|stale|usage: backup-gate.py <node> <max_age_hours> <vmids> [<exempt>] [now_epoch]")
        return 2
    try:
        vmids = ints(argv[3])
        exempt = set(ints(argv[4])) if len(argv) > 4 else set()
        limits = limits_from(argv[6]) if len(argv) > 6 else {}
        entries, storages = reader(argv[1])
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        print(f"GATE|stale|could not read the backup storages: {type(e).__name__}")
        return 1
    now = float(argv[5]) if len(argv) > 5 and argv[5] else time.time()
    ok, line = judge(entries, storages, float(argv[2]), vmids, exempt, now, limits)
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
