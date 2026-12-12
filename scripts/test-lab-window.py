#!/usr/bin/env python3
"""Test the unattended maintenance windows end to end, offline. Reverse-Flash and Clock King play the villains.

    python3 scripts/test-lab-window.py

It proves, with fakes and no route to the lab:
  - the clock picks the right batch in winter and summer, and `none` in the wrong hour
  - the backup gate refuses an old, failed or missing backup
  - a batch passes only when every guest reported, and Reverse-Flash's two faults (broken apt, a guest
    left down) make it fail
  - the alert path sends exactly one message on failure, with the run link and no token, and
    fails loudly when it cannot send
  - the watch notices a missed window and stays quiet about a failed one that already alerted
  - Kuma mutes each batch's guests and no others, matches the real monitors, and avoids the
    backup windows, with the real provisioner reconciling the declared windows
  - lab-playbook.sh and lab-action.sh refuse values and callers the windows must not accept
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "ansible" / "playbooks" / "files"))
import importlib.util  # noqa: E402

import yaml  # noqa: E402

spec = importlib.util.spec_from_file_location("lab_window", ROOT / "scripts" / "lab-window.py")
lw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lw)
_bg = importlib.util.spec_from_file_location("backup_gate", ROOT / "ansible/playbooks/files/backup-gate.py")
backup_gate = importlib.util.module_from_spec(_bg)
_bg.loader.exec_module(backup_gate)

failures = []


def check(cond, msg):
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")
    if not cond:
        failures.append(msg)


def utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def refuses(fn, *a):
    try:
        fn(*a)
    except lw.Refused as e:
        return str(e)
    return None


# ---------------------------------------------------------------- the clock
print("== plan: ET slots through DST")
check(lw.plan(utc("2026-12-12T09:30:00Z"))[0] == "apps", "winter Sat 04:30 EST (09:30 UTC) is apps")
check(lw.plan(utc("2026-12-12T08:30:00Z"))[0] == "none", "winter Sat 03:30 EST, the backup hour, is none")
check(lw.plan(utc("2026-07-11T08:30:00Z"))[0] == "apps", "summer Sat 04:30 EDT (08:30 UTC) is apps")
check(lw.plan(utc("2026-07-11T09:30:00Z"))[0] == "none", "summer Sat 05:30 EDT is none")
check(lw.plan(utc("2026-12-12T10:00:00Z"))[0] == "platform", "Sat 05:00 EST is platform")
check(lw.plan(utc("2026-12-14T09:31:00Z"))[0] == "plex", "Mon 04:31 EST is plex")
check(lw.plan(utc("2026-12-13T09:30:00Z"))[0] == "none", "Sunday 04:30 is none: Plex's weekly backup holds 04:00")
check(lw.plan(utc("2026-12-15T09:30:00Z"))[0] == "none", "Tuesday 04:30 is none")

# ---------------------------------------------------------------- batches
print("== the batches file")
rows = lw.read_batches()
check(len({v for _, v, _ in rows}) == len(rows), f"{len(rows)} guests, no VMID twice")
only, known = lw.vmids("platform", rows)
check(only.split(",")[-1] == "223", "Vault (223) patches last in its batch")
check("232" not in only and "233" not in only and "250" not in only,
      "the runners that run the window are never in a batch")
check(refuses(lw.vmids, "skip", rows) and refuses(lw.vmids, "all", rows), "skip and unknown names are not batches")
with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
    f.write("# nothing\n")
check(refuses(lw.read_batches, f.name), "an empty batches file is a refusal, not a clean run")

# ---------------------------------------------------------------- backup gate
print("== backup gate")
now = 1_800_000_000
tasks = [{"status": "OK", "endtime": now - 3600 * 5}, {"status": "ERROR", "endtime": now - 600}]
check(backup_gate.judge(tasks, 30, now)[0], "a 5-hour-old OK backup passes a 30-hour gate")
check(not backup_gate.judge([{"status": "OK", "endtime": now - 3600 * 40}], 30, now)[0], "a 40-hour-old backup is stale")
check(not backup_gate.judge([{"status": "ERROR", "endtime": now - 60}], 30, now)[0], "a failed backup alone is stale")
check(not backup_gate.judge([], 30, now)[0], "no task at all is stale, never ok")

# ---------------------------------------------------------------- verify, with Scarecrow
print("== verify: Reverse-Flash plants faults")


def log_for(batch, fail=None, down=None, failed=0, unreach=0, rc=0):
    only_ids = [int(x) for x in lw.vmids(batch, rows)[0].split(",")]
    rows_by = {v: "remaining=0|reboot=no" for v in only_ids if v != down}
    if fail:
        rows_by[fail] = "RESULT|apt failed"
    blob = ", ".join(f"{k}: '{v}'" for k, v in rows_by.items())
    return (f"msg: pve03: listed 12 guests, read {len(rows_by)} of {len(only_ids)} chosen. Rows by vmid: {{{blob}}}\n"
            f"playbook apply base/patch-guests.yml: 3 of 3 hosts, changed=4, skipped=0, failed={failed}, "
            f"unreachable={unreach} (ansible exit {rc})\n")


ok = lw.verify("apps", rows, log_for("apps"))
check("11 of 11 guests reported" in ok, f"a clean apps run passes and says what it read: {ok}")
check(refuses(lw.verify, "apps", rows, log_for("apps", failed=1, rc=2)), "Reverse-Flash broken-apt: a failed host fails the batch")
check(refuses(lw.verify, "apps", rows, log_for("apps", down=104)),
      "Reverse-Flash leave-down: a guest with no report fails the batch and is named")
check("104" in (refuses(lw.verify, "apps", rows, log_for("apps", down=104)) or ""), "the failure names guest 104")
check(refuses(lw.verify, "apps", rows, "nothing here"), "a log with no summary line fails: the run did not finish")
check(refuses(lw.verify, "apps", rows, log_for("apps", unreach=1, rc=4)), "an unreachable node fails the batch")

# ---------------------------------------------------------------- alert path
print("== the alert: exactly one message, no token")
TOKEN = "tok-" + "x" * 40
got = []


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        got.append((self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
logf = Path(tempfile.mkdtemp()) / "window.log"
logf.write_text("task\nGATE|stale|newest OK backup is 41.0h old, limit 30h, read 12 tasks\n")
env = dict(os.environ, NOTIFY_URL=f"http://127.0.0.1:{srv.server_port}/v1/notify", NOTIFY_TOKEN=TOKEN)
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "platform", "failed", "https://example.test/run/1", str(logf)],
                   capture_output=True, text=True, env=env)
check(p.returncode == 0 and len(got) == 1, f"one failure sends one message (sent {len(got)}, exit {p.returncode})")
body = got[0][1] if got else {}
check(got and got[0][0] == f"Bearer {TOKEN}", "the bearer travels in the header")
check("platform" in body.get("message", "") and "https://example.test/run/1" in body.get("message", "")
      and "GATE|stale" in body.get("message", ""), f"the message names the batch, the cause and the run: {body.get('message')}")
check(TOKEN not in json.dumps(body) and TOKEN not in p.stdout + p.stderr, "the token appears in no body and no output")
env2 = {k: v for k, v in env.items() if k != "NOTIFY_TOKEN"}
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env2)
check(p.returncode != 0 and len(got) == 1, "no token: the step fails red and sends nothing")
env3 = dict(env, NOTIFY_URL="http://127.0.0.1:1/v1/notify")
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env3)
check(p.returncode != 0, "an unreachable endpoint fails the step, so a lost alert is red")

# ---------------------------------------------------------------- watch
print("== the watch: a missed window")
now_t = utc("2026-12-15T17:00:00Z")
runs = [{"conclusion": "success", "created": "2026-12-12T09:30:00Z"},
        {"conclusion": "failure", "created": "2026-12-12T10:00:00Z"},
        {"conclusion": "success", "created": "2026-12-14T09:30:00Z"},
        {"conclusion": "success", "created": "2026-12-12T08:30:00Z"}]
r = lw.watch(runs, now_t)
check("every batch has a finished run" in r, f"a failed run counts as run, it already alerted: {r}")
check("platform" in (refuses(lw.watch, runs[:1] + runs[2:], now_t) or ""), "platform never ran: the watch names it")
check(refuses(lw.watch, [], now_t) is not None, "no runs at all is a miss, never a clean result")
check(refuses(lw.watch, [{"conclusion": "success", "created": "2026-12-01T09:30:00Z"}] * 3, now_t),
      "runs older than 8 days do not count")
check(refuses(lw.watch, [{"conclusion": "cancelled", "created": "2026-12-12T09:30:00Z"}], now_t),
      "a cancelled run is not a finished window")

# ---------------------------------------------------------------- Kuma
print("== Kuma: mute and unmute per batch")
defaults = yaml.safe_load((ROOT / "ansible/roles/uptime-kuma/defaults/main.yml").read_text())
wins = {w["title"]: w for w in defaults["uptime_kuma_maintenances"]}
names = set()


def walk(o):
    if isinstance(o, dict):
        if isinstance(o.get("name"), str):
            names.add(o["name"])
        for v in o.values():
            walk(v)
    elif isinstance(o, list):
        for v in o:
            walk(v)


walk(defaults)
for b in lw.PATCH_BATCHES:
    w = wins.get(f"patch-window-{b}")
    check(w is not None, f"a Kuma window exists for batch {b}")
    if w:
        check(all(m in names for m in w["monitors"]), f"every {b} monitor is a declared monitor")
check(not set(wins["patch-window-apps"]["monitors"]) & set(wins["patch-window-platform"]["monitors"]),
      "apps and platform windows mute different monitors")
check(set(wins["patch-window-plex"]["monitors"]) == {"plex-home", "plex-remote"}, "the plex window mutes Plex only")


def minutes(w):
    mi, h, _d, _m, dow = w["cron"].split()
    return int(dow), int(h) * 60 + int(mi), int(h) * 60 + int(mi) + w["duration_minutes"]


check(minutes(wins["patch-window-apps"])[2] <= minutes(wins["patch-window-platform"])[1] + 10,
      "the apps window ends about when platform's opens")
check(all(minutes(wins[f"patch-window-{b}"])[1] >= 4 * 60 + 15 for b in lw.PATCH_BATCHES),
      "no patch window opens before 04:15, after the nightly backup (ends 03:15)")
check(all(minutes(wins[f"patch-window-{b}"])[0] != 0 for b in lw.PATCH_BATCHES),
      "no patch window on Sunday, Plex's weekly backup day")

# The real provisioner reconciles the declared windows against a fake Kuma.
stub = types.ModuleType("uptime_kuma_api")
stub.MaintenanceStrategy = Enum("MaintenanceStrategy", {"CRON": "cron"}, type=str)
stub.MonitorType = Enum("MonitorType", "HTTP PORT DNS PUSH KEYWORD")
stub.NotificationType = Enum("NotificationType", "WEBHOOK")
stub.UptimeKumaApi = object
stub.UptimeKumaException = type("UptimeKumaException", (Exception,), {})
sys.modules.setdefault("uptime_kuma_api", stub)
sys.path.insert(0, str(ROOT / "ansible/roles/uptime-kuma/files"))
import provision_kuma  # noqa: E402


class FakeKuma:
    def __init__(self, monitor_names):
        self.mon = [{"name": n, "id": i} for i, n in enumerate(sorted(monitor_names), 1)]
        self.maint, self.links, self.calls = {}, {}, []

    def get_monitors(self): return list(self.mon)
    def get_maintenances(self): return [dict(m, id=i) for i, m in self.maint.items()]
    def add_maintenance(self, **kw):
        self.calls.append("add"); mid = len(self.maint) + 1; self.maint[mid] = dict(kw)
        return {"maintenanceID": mid}
    def edit_maintenance(self, mid, **kw): self.calls.append("edit"); self.maint[mid] = dict(kw)
    def get_monitor_maintenance(self, mid): return [{"id": i} for i in self.links.get(mid, [])]
    def add_monitor_maintenance(self, mid, ms): self.calls.append("link"); self.links[mid] = [m["id"] for m in ms]


specs = [w for t, w in wins.items() if t.startswith("patch-window-")]
kuma = FakeKuma(names)
res = {"failed": [], "maintenances_created": [], "maintenances_updated": [], "maintenance_monitors": {}}
provision_kuma.reconcile_maintenances(kuma, specs, res)
check(not res["failed"], f"the provisioner accepts all three patch windows: {res['failed']}")
check(sorted(res["maintenances_created"]) == sorted(w["title"] for w in specs), "it creates each window once")
by_id = {m["name"]: m["id"] for m in kuma.mon}
for w in specs:
    mid = next(i for i, m in kuma.maint.items() if m.get("title") == w["title"])
    check(sorted(kuma.links[mid]) == sorted(by_id[n] for n in w["monitors"]),
          f"{w['title']} mutes exactly its {len(w['monitors'])} monitors and no others")
kuma.calls.clear()
res = {"failed": [], "maintenances_created": [], "maintenances_updated": [], "maintenance_monitors": {}}
provision_kuma.reconcile_maintenances(kuma, specs, res)
check(not kuma.calls, f"a second run changes nothing: {kuma.calls}")
res = {"failed": [], "maintenances_created": [], "maintenances_updated": [], "maintenance_monitors": {}}
provision_kuma.reconcile_maintenances(FakeKuma(names - {"plex-home"}), specs, res)
check(any("plex-home" in f["error"] for f in res["failed"]), "a renamed monitor fails the provisioner, never mutes less")

# ---------------------------------------------------------------- the gate in the scripts
print("== the scripts refuse what a window must not accept")
sh = lambda *a, **e: subprocess.run(list(a), capture_output=True, text=True, env=dict(os.environ, **e), cwd=ROOT)
p = sh("bash", "scripts/lab-playbook.sh", "apply", "base/patch-guests.yml", LAB_PATCH_ONLY="101;rm -rf /", LAB_PATCH_KNOWN="101")
check(p.returncode == 2 and "comma-separated VMIDs" in p.stderr, "a non-numeric VMID list is refused before Docker")
p = sh("bash", "scripts/lab-playbook.sh", "apply", "services/upgrade-authentik.yml", LAB_PATCH_ONLY="101", LAB_PATCH_KNOWN="101")
check(p.returncode == 2 and "only to base/patch-guests.yml" in p.stderr, "window variables apply to the patch play and no other")
p = sh("bash", "scripts/lab-action.sh", "playbook_window", "apps", GITHUB_EVENT_NAME="workflow_dispatch",
       GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-window.yml@refs/heads/main")
check(p.returncode == 2 and "only from lab-window.yml on a schedule" in p.stderr, "a dispatch cannot run playbook_window")
p = sh("bash", "scripts/lab-action.sh", "playbook_window", "apps", GITHUB_EVENT_NAME="schedule",
       GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-action.yml@refs/heads/main")
check(p.returncode == 2, "another workflow's schedule cannot run playbook_window")
p = sh("bash", "scripts/lab-action.sh", "playbook_window", "../etc", GITHUB_EVENT_NAME="schedule",
       GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-window.yml@refs/heads/main")
check(p.returncode == 2, "a batch name that is not in the file is refused")
play = (ROOT / "ansible/playbooks/base/patch-guests.yml").read_text()
check("security_patch_known_vmids" in play and "Fail on a running guest no batch names" in play,
      "the play fails on a running guest no batch names")
g = sh("python3", "scripts/lab-playbook-guard.py", "base/patch-guests.yml")
check(g.returncode == 0, f"the playbook guard still allows the patch play: {g.stdout.strip().splitlines()[-1:]}")

# ---------------------------------------------------------------- the duo's strike guard
print("== Reverse-Flash and Clock King")
tgt = Path(tempfile.mkdtemp()) / "t.txt"
tgt.write_text("dc 215 gotham-1 pve03 decoy\ndc 216 gotham-2 pve03 decoy\nmarvel 210 titan-1 pve03 decoy\n")
NOON = "2026-12-12T12:00:00-05:00"
vg = lambda who, now=NOON, *x: sh(sys.executable, "scripts/villain/guard.py", "check", who, "--targets", str(tgt), "--seed", "4", "--now", now, *x)
g = vg("reverse-flash")
check(g.returncode == 0 and g.stdout.count("victim ") == 1 and "gotham-" in g.stdout and "titan-" not in g.stdout
      and ("broken-apt" in g.stdout or "leave-down" in g.stdout), f"Reverse-Flash picks one Gotham decoy and one fault:\n{g.stdout}")
g = vg("clock-king")
check(g.returncode == 0 and ("clock-skew" in g.stdout or "hold-lock" in g.stdout), "Clock King picks a time fault")
g = vg("duo")
check(g.returncode == 0 and g.stdout.count("victim ") == 2 and "strike id duo-" in g.stdout,
      f"the duo strikes two different decoys under one strike ID:\n{g.stdout}")
ids = [l.split()[1] for l in g.stdout.splitlines() if l.strip().startswith("victim")]
check(len(set(ids)) == 2, "the two victims differ")
tgt1 = Path(tempfile.mkdtemp()) / "t1.txt"; tgt1.write_text("dc 215 gotham-1 pve03 decoy\n")
g = sh(sys.executable, "scripts/villain/guard.py", "check", "duo", "--targets", str(tgt1), "--now", NOON)
check(g.returncode == 1, "with one decoy the duo refuses and does not double up")
check(vg("duo", "2026-12-12T04:20:00-05:00").returncode == 0, "they may strike just before the patch window")
check(vg("duo", "2026-12-12T02:40:00-05:00").returncode == 1, "they never strike in the backup hours")

print(f"== {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
