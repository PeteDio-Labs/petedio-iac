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
import re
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
print("== plan: each schedule entry names one UTC hour, so the twin of a slot plans none")
A8, A9, P9, P10, X8, X9 = "30 8 * * 6", "30 9 * * 6", "0 9 * * 6", "0 10 * * 6", "30 8 * * 1", "30 9 * * 1"
# Winter (EST, UTC-5): 09:30 UTC is 04:30 ET. Summer (EDT, UTC-4): 08:30 UTC is 04:30 ET.
check(lw.plan(utc("2026-12-14T03:00:00Z"), "30 9 * * 6")[0] == "none", "a Saturday entry that starts early on Monday patches nothing")
check(lw.plan(utc("2026-12-14T09:31:00Z"), "30 9 * * 6")[0] == "none", "a Saturday entry that starts on Monday patches nothing")
check(lw.plan(utc("2026-12-12T09:31:00Z"), A9)[0] == "apps", "winter Saturday: the 09:30 UTC entry is apps")
check(lw.plan(utc("2026-12-12T08:31:00Z"), A8)[0] == "none", "winter Saturday: the 08:30 UTC twin is none (03:30 EST, the backup hour)")
check(lw.plan(utc("2026-07-11T08:31:00Z"), A8)[0] == "apps", "summer Saturday: the 08:30 UTC entry is apps")
check(lw.plan(utc("2026-07-11T09:31:00Z"), A9)[0] == "none", "summer Saturday: the 09:30 UTC twin is none (05:30 EDT)")
check(lw.plan(utc("2026-12-12T10:02:00Z"), P10)[0] == "platform" and lw.plan(utc("2026-12-12T09:02:00Z"), P9)[0] == "none",
      "winter platform: 10:00 UTC is platform, its 09:00 twin is none")
check(lw.plan(utc("2026-07-11T09:02:00Z"), P9)[0] == "platform" and lw.plan(utc("2026-07-11T10:02:00Z"), P10)[0] == "none",
      "summer platform: 09:00 UTC is platform, its 10:00 twin is none")
check(lw.plan(utc("2026-12-14T09:30:00Z"), X9)[0] == "plex" and lw.plan(utc("2026-12-14T08:30:00Z"), X8)[0] == "none", "Monday plex, winter")
# A late run keeps its entry's answer, whatever the clock says.
b_, _, late_ = lw.plan(utc("2026-12-12T09:45:00Z"), A9)
check(b_ == "apps" and not late_, "an apps run 15 minutes late still patches, inside its Kuma window")
b_, _, late_ = lw.plan(utc("2026-12-12T10:40:00Z"), A9)
check(b_ == "apps" and late_, "an apps run 70 minutes late keeps its batch and is marked late: the workflow refuses and alerts")
b_, _, late_ = lw.plan(utc("2026-12-12T09:51:00Z"), A9)
check(late_, "21 minutes late is late; the limit is 20")
check(lw.plan(utc("2026-12-12T09:50:00Z"), A8)[0] == "none" and not lw.plan(utc("2026-12-12T09:50:00Z"), A8)[2], "a none run is never late, never refused")
check(lw.plan(utc("2026-12-12T09:50:00Z"), A8)[0] == "none", "the winter twin delayed into the real hour is still none: no double patch")
for day, entries in (("2026-12-12", (A8, A9, P9, P10)), ("2026-07-11", (A8, A9, P9, P10)), ("2026-12-14", (X8, X9)), ("2026-07-13", (X8, X9))):
    live = [c for c in entries if lw.plan(utc(f"{day}T11:00:00Z"), c)[0] != "none"]
    names = [lw.plan(utc(f"{day}T11:00:00Z"), c)[0] for c in live]
    check(sorted(names) == (["apps", "platform"] if "plex" not in "".join(names) and len(entries) == 4 else ["plex"]),
          f"on {day} exactly one entry per slot is live: {names}")
for cron_, at_, want_ in (("30 9 * * 6", "2026-12-12T15:05:00Z", "none"), ("30 9 * * 6", "2026-12-12T09:40:00Z", "apps")):
    o_ = subprocess.run([sys.executable, str(ROOT / "scripts/lab-window.py"), "plan", "--cron", cron_, "--now", at_], capture_output=True, text=True)
    check(f"batch={want_}" in o_.stdout and "late=false" in o_.stdout, f"a schedule run at {at_} plans {want_} and is never marked late: {o_.stdout!r}")
check(refuses(lw.plan, utc("2026-12-12T09:30:00Z"), "30 8,9 * * 6"), "a two-hour entry is refused: it cannot tell the firings apart")
check(refuses(lw.plan, utc("2026-12-12T09:30:00Z"), "*/5 * * * *"), "an unsupported schedule entry is refused")
print("== plan --slot: Reflex dispatches at the slot, and the clock decides")
check(lw.plan_slot(utc("2026-12-12T09:30:05Z"), "apps")[:1] == ("apps",) and not lw.plan_slot(utc("2026-12-12T09:30:05Z"), "apps")[2], "apps at 4:30:05 AM ET Saturday patches on time")
check(lw.plan_slot(utc("2026-12-12T09:29:00Z"), "apps")[0] == "apps", "a dispatch a minute early still belongs to the slot")
check(lw.plan_slot(utc("2026-12-12T09:20:00Z"), "apps")[0] == "none", "ten minutes early is none")
check(lw.plan_slot(utc("2026-12-12T10:02:00Z"), "platform")[0] == "platform", "platform at 5:02 AM ET Saturday")
check(lw.plan_slot(utc("2026-12-14T09:31:00Z"), "plex")[0] == "plex", "plex Monday 4:31 AM ET")
check(lw.plan_slot(utc("2026-12-14T09:31:00Z"), "apps")[0] == "none", "naming the wrong slot at Monday 4:31 plans none: the clock decides")
check(lw.plan_slot(utc("2026-12-15T09:31:00Z"), "plex")[0] == "none", "plex dispatched on a Tuesday plans none")
b_, _, late_ = lw.plan_slot(utc("2026-12-12T09:55:00Z"), "apps")
check(b_ == "apps" and late_, "a dispatch 25 minutes late keeps its batch and is marked late: the workflow refuses and alerts")
check(lw.plan_slot(utc("2026-12-12T14:00:00Z"), "apps")[0] == "none", "a dispatch hours after the slot is none, never a patch")
check(lw.plan_slot(utc("2026-07-11T08:31:00Z"), "apps")[0] == "apps" and lw.plan_slot(utc("2026-07-11T09:31:00Z"), "apps")[2] and lw.plan_slot(utc("2026-07-11T13:00:00Z"), "apps")[0] == "none",
      "summer: the slot is 08:30 UTC; 09:31 UTC is an hour late and refused, and 13:00 UTC is none")
check(refuses(lw.plan_slot, utc("2026-12-12T09:30:00Z"), "watch"), "a slot that is not a patch batch is refused")
check(refuses(lw.plan_slot, utc("2026-12-12T09:30:00Z"), "apps;rm"), "a slot with shell characters is refused")
print("== the dispatch trigger")
sched = yaml.safe_load((ROOT / ".github/workflows/lab-window.yml").read_text())
crons = [e["cron"] for e in sched[True]["schedule"]]
check(all(len(c.split()[1].split(",")) == 1 for c in crons), f"every cron in the workflow names one hour: {crons}")
check(set(crons) - {"0 17 * * 2"} == set(lw.SCHEDULE_BATCH), "the watch's map and the workflow's crons list the same entries")
check(sched["defaults"]["run"]["shell"] == "bash", "the workflow runs bash, so every `| tee` keeps pipefail")
disp = sched[True]["workflow_dispatch"]["inputs"]["slot"]
check(disp["options"] == ["apps", "platform", "plex"] and disp["type"] == "choice", "the dispatch takes one of the three patch batches, nothing free-form")
check(set(sched[True]) == {"schedule", "workflow_dispatch"}, "the workflow starts on a schedule or a dispatch and nothing else")
mint = next(s_ for s_ in sched["jobs"]["patch"]["steps"] if "mint lab-window" in s_.get("name", ""))
check("lab-window-dispatch" in mint["with"]["role"] and "workflow_dispatch" in mint["with"]["role"], "a dispatch signs in as lab-window-dispatch, a schedule run as lab-window")
tf = (ROOT / "environments/homelab/vault-config/ssh.tf").read_text()
check('event_name   = "workflow_dispatch"' in tf and 'role_name         = "lab-window-dispatch"' in tf, "the Vault role for the dispatch event is declared")
wf_text = (ROOT / ".github/workflows/lab-window.yml").read_text()
check("event=schedule" not in wf_text.split("Read this workflow's runs")[1].split("Check no window was missed")[0],
      "the watch reads runs of every event, so a dispatched run that patched is counted")
now_ = utc("2026-12-16T17:00:00Z")
runs_ = [{"title": f"lab-window dispatch {b}", "conclusion": "success", "created": "2026-12-14T09:30:30Z", "patched": True} for b in ("apps", "platform", "plex")]
check("every batch has a run that patched" in lw.watch(runs_, now_), "the watch counts a dispatched run that patched, by its title")
check(refuses(lw.watch, runs_[:2] + [dict(runs_[2], patched=False)], now_), "a dispatched run that patched nothing counts for nothing")
check(sched["jobs"]["watch"]["if"].count("schedule") == 1 and "dispatch" not in sched["jobs"]["watch"]["if"], "the watch stays on its schedule")
late_step = next((s_ for s_ in sched["jobs"]["patch"]["steps"] if "started after its Kuma window" in s_.get("name", "")), None)
patch_step = next(s_ for s_ in sched["jobs"]["patch"]["steps"] if s_.get("name") == "Patch the batch")
steps_ = sched["jobs"]["patch"]["steps"]
check(late_step is not None and "late == 'true'" in late_step["if"] and "exit 1" in late_step["run"], "the workflow refuses a late run with a red step")
check(steps_.index(late_step) < steps_.index(patch_step), "the late check runs before the patch step")
kc = yaml.safe_load((ROOT / ".github/workflows/keys-check.yml").read_text())
step = next(s_ for s_ in kc["jobs"]["check"]["steps"] if "maintenance windows" in s_.get("name", ""))
check(step.get("shell") == "bash" and "pipefail" in step["run"], "the CI step for this test keeps the test's exit status")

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
print("== backup gate, per guest, from the archives")
now = 1_800_000_000
H = 3600
arch = [{"volid": "nfs:backup/vzdump-lxc-101-x.tar.zst", "vmid": 101, "ctime": now - 5 * H},
        {"volid": "nfs:backup/vzdump-lxc-102-x.tar.zst", "vmid": 102, "ctime": now - 6 * H},
        {"volid": "nfs:backup/vzdump-lxc-104-old.tar.zst", "vmid": 104, "ctime": now - 80 * H}]
# A nightly `--all` job has no per-guest task id; these archives are the evidence the gate reads.
check(backup_gate.judge(arch, 2, 30, [101, 102], set(), now)[0], "guests with an archive under 30 hours pass, with no task id anywhere")
ok_, line = backup_gate.judge(arch, 2, 30, [101, 102, 104], set(), now)
check(not ok_ and "104" in line, f"a guest whose newest archive is 80 hours old fails and is named: {line}")
ok_, line = backup_gate.judge(arch, 2, 30, [101, 999], set(), now)
check(not ok_ and "999" in line, f"a guest with no archive fails and is named: {line}")
check(backup_gate.judge(arch, 2, 30, [101, 223, 249], {223, 249}, now)[0], "exempt guests (Vault, staging) need no archive")
arch244 = arch + [{"volid": "nfs:backup/vzdump-lxc-244-x.tar.zst", "vmid": 244, "ctime": now - 56 * H}]
check(not backup_gate.judge(arch244, 2, 30, [101, 244], set(), now)[0], "a weekly guest 56 hours old fails the 30 hour default")
check(backup_gate.judge(arch244, 2, 30, [101, 244], set(), now, {244: 192.0})[0], "a weekly guest 56 hours old passes its own 192 hour limit")
check(not backup_gate.judge(arch244, 2, 30, [101, 244], set(), now, {244: 48.0})[0], "a per-guest limit still fails a guest past it")
check(backup_gate.limits_from("244:192,101:48") == {244: 192.0, 101: 48.0}, "limits parse as vmid:hours")
check(not backup_gate.judge(arch, 0, 30, [101], set(), now)[0], "no active backup storage read is stale, never ok")
check(not backup_gate.judge([], 2, 30, [101], set(), now)[0], "no archive at all is stale")
check(not backup_gate.judge(arch, 2, 30, [], set(), now)[0], "no chosen guest is not a pass")
rc_ = backup_gate.main(["x", "pve03", "30", "101,102", "", str(now)], reader=lambda node: (arch, 2))
check(rc_ == 0, "main() passes with a reader that returns the archives")
rc_ = backup_gate.main(["x", "pve03", "30", "101", ""], reader=lambda node: (_ for _ in ()).throw(OSError("no pvesh")))
check(rc_ == 1, "main() reports stale when the storages cannot be read")
check("246" not in lw.vmids("apps", lw.read_batches())[0].split(","), "246 (no backup job on pve01) is not patched by a window")

# ---------------------------------------------------------------- verify, with Scarecrow
print("== verify: Reverse-Flash plants faults")


def log_for(batch, fail=None, down=None, failed=0, unreach=0, rc=0, gate="ok", skip_report=None):
    only_ids = [int(x) for x in lw.vmids(batch, rows)[0].split(",")]
    chosen = [v for v in only_ids if v != down]
    rows_by = {v: "remaining=0|reboot=no" for v in chosen if v != skip_report}
    if fail:
        rows_by[fail] = "RESULT|apt failed"
    blob = ", ".join(f"{k}: '{v}'" for k, v in rows_by.items())
    return (f"msg: pve03: Chosen: {chosen}. Not running on this node: []\n"
            f"msg: GATE|{gate}|3 guests each have an OK backup under 30h\n"
            f"msg: pve03: listed 12 guests, read {len(rows_by)} of {len(chosen)} chosen. Rows by vmid: {{{blob}}}\n"
            f"playbook apply base/patch-guests.yml: 3 of 3 hosts, changed=4, skipped=0, failed={failed}, "
            f"unreachable={unreach} (ansible exit {rc})\n")


ok = lw.verify("apps", rows, log_for("apps"))
check("9 of 9 chosen guests reported" in ok, f"a clean apps run passes and says what it read: {ok}")
check(refuses(lw.verify, "apps", rows, log_for("apps", failed=1, rc=2)), "Reverse-Flash broken-apt: a failed host fails the batch")
r = refuses(lw.verify, "apps", rows, log_for("apps", skip_report=104))
check(r and "104" in r, f"a chosen guest that did not report fails and is named: {r}")
d = lw.verify("apps", rows, log_for("apps", down=104))
check("1 not running [104]" in d, f"Reverse-Flash leave-down: a stopped guest is listed, never dropped (Kuma alerts): {d}")
check(refuses(lw.verify, "apps", rows, log_for("apps", gate="stale")), "a stale backup gate fails the batch")
check(refuses(lw.verify, "apps", rows, log_for("apps").replace("GATE|ok", "GATE|skipped")), "no ok gate line at all fails the batch")
check(refuses(lw.verify, "apps", rows, "nothing here"), "a log with no summary line fails: the run did not finish")
check(refuses(lw.verify, "apps", rows, log_for("apps", unreach=1, rc=4)), "an unreachable node fails the batch")
check(refuses(lw.verify, "apps", rows, log_for("apps").replace("Chosen: [", "Chosen: [9999] #[")),
      "a node that chose none of the batch fails")
driver = log_for("apps").replace("playbook apply base/patch-guests.yml: 3 of 3 hosts", "patch window apps: 3 of 3 nodes").replace("(ansible exit", "(exit")
check("9 of 9 chosen guests reported" in lw.verify("apps", rows, driver), "lab-patch-window.sh's summary line passes the same check (PET-1260)")
check(refuses(lw.verify, "apps", rows, driver.replace("3 of 3 nodes", "2 of 3 nodes")), "a driver run that stopped before the last node fails")

# ---------------------------------------------------------------- alert path
print("== the rest batch is manual only")
only_r, known_r = lw.vmids("rest", lw.read_batches())
check(only_r.split(",") == ["237", "247", "248", "251", "252", "253", "254", "224", "225", "226", "227", "228", "229"], f"rest names the manual guests: {only_r}")
check("210" in known_r.split(",") and "254" in known_r.split(","), "the known list holds the decoys and the newer guests, so the batch check passes")
check(all(sl[3] != "rest" for sl in lw.SLOTS), "no window slot runs rest")
check(refuses(lw.vmids, "skip", lw.read_batches()), "skip is not a batch")
print("== every container this repo declares is on a line")
# A running guest on no line fails every batch on its node before it patches, so a new guest must be added here.
listed = {v for _, v, _ in lw.read_batches()}
declared = set()
for tf in sorted((ROOT / "environments/homelab").glob("*.tf")):
    declared |= {int(v) for v in re.findall(r"^\s*(?:vm_id|vmid)\s*=\s*(\d+)\s*$", tf.read_text(), re.M)}
declared |= set(range(226, 230))  # ci-workers.tf computes these ids from ci_worker_count (0 to 4)
check(len(declared) > 15, f"the scan read {len(declared)} declared ids")
check(not (declared - listed), f"declared ids with no line in lab-window-batches.txt: {sorted(declared - listed)}")

print("== the alert: exactly one message, no token")
TOKEN = "tok-" + "x" * 40
got = []
OUTCOME = ["posted"]


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        got.append((self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"outcome": OUTCOME[0]}).encode())

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
logf = Path(tempfile.mkdtemp()) / "window.log"
logf.write_text("task\nGATE|stale|newest OK backup is 41.0h old, limit 30h, read 12 tasks\n")
env = dict(os.environ, NOTIFY_URL=f"http://127.0.0.1:{srv.server_port}/v1/post", NOTIFY_TOKEN=TOKEN)
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "platform", "failed", "https://example.test/run/1", str(logf)],
                   capture_output=True, text=True, env=env)
check(p.returncode == 0 and len(got) == 1, f"one failure sends one message (sent {len(got)}, exit {p.returncode})")
body = got[0][1] if got else {}
check(got and got[0][0] == f"Bearer {TOKEN}", "the bearer travels in the header")
check("platform" in body.get("message", "") and "https://example.test/run/1" in body.get("message", "")
      and "GATE|stale" in body.get("message", ""), f"the message names the batch, the cause and the run: {body.get('message')}")
check("<https://example.test/run/1>" in body.get("message", ""), "the run URL is in angle brackets, so Discord shows no preview card")
check(body.get("severity") == "page" and body.get("key") == "lab-window-platform-failed", f"the hub gets severity page and a key per batch and status: {body}")
check("/v1/post" in (ROOT / "scripts/lab-window-notify.sh").read_text(), "the default endpoint is the hub's /v1/post")
check(TOKEN not in json.dumps(body) and TOKEN not in p.stdout + p.stderr, "the token appears in no body and no output")
env2 = {k: v for k, v in env.items() if k != "NOTIFY_TOKEN"}
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env2)
check(p.returncode != 0 and len(got) == 1, "no token: the step fails red and sends nothing")
env3 = dict(env, NOTIFY_URL="http://127.0.0.1:1/v1/post")
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env3)
check(p.returncode != 0, "an unreachable endpoint fails the step, so a lost alert is red")

OUTCOME[0] = "repeat"
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env)
check(p.returncode == 0 and "held as a repeat" in p.stdout, "a repeat is reported as held, not as sent")
OUTCOME[0] = "recorded"
p = subprocess.run([str(ROOT / "scripts/lab-window-notify.sh"), "apps", "failed", "u", str(logf)],
                   capture_output=True, text=True, env=env)
check(p.returncode != 0, "a recorded post sent no message, so the step fails red")
OUTCOME[0] = "posted"

# ---------------------------------------------------------------- watch
print("== the watch: a missed window")
now_t = utc("2026-12-15T17:00:00Z")


def run(cron, created, conclusion="success", patched=True):
    return {"title": f"lab-window {cron}", "conclusion": conclusion, "created": created, "patched": patched}


runs = [run(A9, "2026-12-12T09:30:00Z"), run(P10, "2026-12-12T10:00:00Z", "failure"),
        run(X9, "2026-12-14T09:30:00Z"), run(A9, "2026-12-12T08:30:00Z", patched=False)]
r = lw.watch(runs, now_t)
check("every batch has a run that patched" in r, f"a failed run that patched counts, it already alerted: {r}")
m = refuses(lw.watch, [x for x in runs if "0 10" not in x["title"]], now_t)
check(m and "platform" in m, f"platform never ran: the watch names it: {m}")
check(refuses(lw.watch, [], now_t) is not None, "no runs at all is a miss, never a clean result")
check(refuses(lw.watch, [run(A9, "2026-12-01T09:30:00Z")] * 3, now_t), "runs older than 8 days do not count")
check(refuses(lw.watch, [run(A9, "2026-12-12T09:30:00Z", "cancelled")], now_t), "a cancelled run is not a window")
m = refuses(lw.watch, [run(A9, "2026-12-12T09:30:00Z", patched=False), run(P10, "2026-12-12T10:00:00Z", patched=False),
                       run(X9, "2026-12-14T09:30:00Z", patched=False)], now_t)
check(m, "runs that planned none or never reached the nodes count for nothing (the wrong-hour twin cannot hide a miss)")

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
shared = set(wins["patch-window-apps"]["monitors"]) & set(wins["patch-window-platform"]["monitors"])
check(shared <= {"public-seer"}, f"apps and platform share only the tunnel-fed public-seer monitor: {shared}")
check(not ({"ollama", "search", "tracerr", "authentik", "public-auth", "public-portfolio"} & {m for w in wins.values() if w["title"].startswith("patch-window-") for m in w["monitors"]}),
      "no patch window mutes the monitors of 246, which is on skip and never patched")
check(set(wins["patch-window-plex"]["monitors"]) == {"plex-home", "plex-remote"}, "the plex window mutes Plex only")


def minutes(w):
    mi, h, _d, _m, dow = w["cron"].split()
    return int(dow), int(h) * 60 + int(mi), int(h) * 60 + int(mi) + w["duration_minutes"]


for b in lw.PATCH_BATCHES:
    wd, sh_, sm_, _b = next(x for x in lw.SLOTS if x[3] == b)
    slot_min = sh_ * 60 + sm_
    start, end = minutes(wins[f"patch-window-{b}"])[1], minutes(wins[f"patch-window-{b}"])[2]
    check(start <= slot_min and slot_min + lw.MAX_LATE_MIN + 28 <= end,
          f"{b}: a run {lw.MAX_LATE_MIN} minutes late plus the 28-minute patch step still ends inside its Kuma window ({start // 60:02d}:{start % 60:02d} to {end // 60:02d}:{end % 60:02d})")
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
p = sh("bash", "scripts/lab-action.sh", "playbook_window", "../etc", GITHUB_EVENT_NAME="workflow_dispatch",
       GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-window.yml@refs/heads/main")
check(p.returncode == 2 and "only from lab-window.yml" not in p.stderr, "a dispatch of lab-window.yml passes the event check and still meets the batch check")
p = sh("bash", "scripts/lab-action.sh", "playbook_window", "apps", GITHUB_EVENT_NAME="workflow_dispatch",
       GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-action.yml@refs/heads/main")
check(p.returncode == 2 and "only from lab-window.yml" in p.stderr, "a dispatch of another workflow cannot run playbook_window")
for ev in ("push", "pull_request", "workflow_run"):
    p = sh("bash", "scripts/lab-action.sh", "playbook_window", "apps", GITHUB_EVENT_NAME=ev,
           GITHUB_WORKFLOW_REF="x/y/.github/workflows/lab-window.yml@refs/heads/main")
    check(p.returncode == 2 and "only from lab-window.yml" in p.stderr, f"a {ev} event cannot run playbook_window")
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
check(g.returncode == 0 and ("slow-apt" in g.stdout or "hold-lock" in g.stdout), "Clock King picks a time fault")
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
