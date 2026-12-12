#!/usr/bin/env python3
"""Backup gate for a maintenance window (read-only).

    pvesh get /nodes/<node>/tasks --typefilter vzdump --limit 300 --output-format json \
      | python3 backup-gate.py <max_age_hours> <vmid,vmid,...> [<exempt,vmid,...>] [now_epoch]

Every chosen guest needs its own vzdump task that ended with status OK within the age limit. A
guest with no such task is stale, so a job that skipped one guest cannot hide behind a node that
backed up the rest. Exempt VMIDs are not in the node's job and have their own snapshot. A task list
with no finished task for a guest is stale, never ok. Prints one line, `GATE|ok|...` or
`GATE|stale|...`, and exits 0 only for ok.
"""
import json
import sys
import time


def judge(tasks, max_age_h, vmids, exempt, now):
    newest = {}
    for t in tasks:
        if t.get("status") == "OK" and t.get("endtime") and str(t.get("id", "")).isdigit():
            vid = int(t["id"])
            newest[vid] = max(newest.get(vid, 0), t["endtime"])
    if not vmids:
        return False, "GATE|stale|no guest was chosen, so there is nothing to gate"
    missing, old = [], []
    for v in vmids:
        if v in exempt:
            continue
        if v not in newest:
            missing.append(v)
        elif (now - newest[v]) / 3600.0 > max_age_h:
            old.append((v, round((now - newest[v]) / 3600.0, 1)))
    checked = [v for v in vmids if v not in exempt]
    if missing or old:
        return False, (f"GATE|stale|no OK backup for {missing}; older than {max_age_h}h: {old}; "
                       f"checked {len(checked)} guests in {len(tasks)} tasks")
    return True, (f"GATE|ok|{len(checked)} guests each have an OK backup under {max_age_h}h "
                  f"({len(vmids) - len(checked)} exempt), read {len(tasks)} tasks")


def ints(csv):
    return [int(x) for x in csv.split(",") if x.strip()]


def main(argv):
    if len(argv) < 3:
        print("GATE|stale|usage: backup-gate.py <max_age_hours> <vmids> [<exempt>] [now_epoch]")
        return 2
    try:
        tasks = json.load(sys.stdin)
        vmids = ints(argv[2])
        exempt = set(ints(argv[3])) if len(argv) > 3 else set()
    except ValueError:
        print("GATE|stale|the task list or a VMID list was malformed")
        return 1
    now = float(argv[4]) if len(argv) > 4 else time.time()
    ok, line = judge(tasks, float(argv[1]), vmids, exempt, now)
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
