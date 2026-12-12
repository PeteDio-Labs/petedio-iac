#!/usr/bin/env python3
"""Backup gate for a maintenance window (read-only).

    pvesh get /nodes/<node>/tasks --typefilter vzdump --limit 20 --output-format json \
      | python3 backup-gate.py <max_age_hours> [now_epoch]

Prints one line, `GATE|ok|...` or `GATE|stale|...`, and exits 0 only for ok. It counts a run that
ended with status OK. A list with no finished vzdump task is stale, never ok, so a node that
reports nothing cannot pass.
"""
import json
import sys
import time


def judge(tasks, max_age_h, now):
    ok_ends = [t["endtime"] for t in tasks if t.get("status") == "OK" and t.get("endtime")]
    seen = len(tasks)
    if not ok_ends:
        return False, f"GATE|stale|no finished vzdump task with status OK in {seen} read"
    age_h = (now - max(ok_ends)) / 3600.0
    if age_h > max_age_h:
        return False, f"GATE|stale|newest OK backup is {age_h:.1f}h old, limit {max_age_h}h, read {seen} tasks"
    return True, f"GATE|ok|newest OK backup is {age_h:.1f}h old, limit {max_age_h}h, read {seen} tasks"


def main(argv):
    if len(argv) < 2:
        print("GATE|stale|usage: backup-gate.py <max_age_hours> [now_epoch]")
        return 2
    try:
        tasks = json.load(sys.stdin)
    except ValueError:
        print("GATE|stale|the task list was not JSON")
        return 1
    now = float(argv[2]) if len(argv) > 2 else time.time()
    ok, line = judge(tasks, float(argv[1]), now)
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
