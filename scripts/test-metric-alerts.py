#!/usr/bin/env python3
"""Test roles/metric-alerts' evaluator (PET-708) without a Prometheus or a Discord.

The failures this guards against are silent ones: a rule that reads an empty store as "all well", a
marker written for a post that never arrived, a RESOLVED posted for something that never fired, and a
bot token in curl's argv. It drives the real script against a fake store, a fake post and, for the
end-to-end cases, a local HTTP server and a curl shim.

Run:  python3 scripts/test-metric-alerts.py
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT = os.path.join(ROOT, "ansible", "roles", "metric-alerts", "files", "metric-alerts.py")
spec = importlib.util.spec_from_file_location("metric_alerts", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + detail))
    if not ok:
        failures.append(name)


def series(host, value="0.9"):
    return {"metric": {"host": host, "job": "node", "instance": host + ":9100"}, "value": [0, value]}


RULES = [{"name": "disk-full", "severity": "page", "summary": "Root is over 85 percent", "expr": "x", "for_runs": 3}]
posts = []


def fake_post(text):
    posts.append(text)
    return True


def run(state, result, rules=RULES, post_fn=fake_post, mode="run", fail=False, quiet_fn=lambda ts: False):
    def query_fn(expr):
        if fail:
            raise OSError("store down")
        return result
    return m.evaluate(rules, state, query_fn=query_fn, post_fn=post_fn, mode=mode, quiet_fn=quiet_fn, event_fn=lambda *a: True)


# 1. A series posts only after for_runs consecutive runs, and only once.
state = {}
for _ in range(2):
    rc, _, state = run(state, [series("a")])
check("no post before for_runs", posts == [], str(posts))
rc, _, state = run(state, [series("a")])
check("one post at for_runs", len(posts) == 1 and posts[0].startswith("FIRING: Root is over 85 percent (host=a)"), str(posts))
rc, _, state = run(state, [series("a")])
check("no second post while it keeps firing", len(posts) == 1)

# 2. A series that clears posts nothing (Pedro, 2026-12-11), and nor does one that never posted.
rc, _, state = run(state, [])
check("a cleared series posts no RESOLVED", len(posts) == 1, str(posts))
rc, _, state = run(state, [])
check("still no RESOLVED", len(posts) == 1)
posts.clear()
state = {}
rc, _, state = run(state, [series("b")])
rc, _, state = run(state, [])
check("a series that never posted resolves silently", posts == [] and state == {}, str(state))

# 2b. A `source: loki` rule is read from Loki, not Prometheus, and a failed Loki read is a failed run.
posts.clear()
LOG_RULE = [{"name": "log-errors-high", "source": "loki", "severity": "page", "summary": "errors", "expr": "logql", "for_runs": 1}]
seen_exprs = []
rc, _, _ = m.evaluate(LOG_RULE, {}, query_fn=lambda e: (_ for _ in ()).throw(AssertionError("prom read")), loki_fn=lambda e: seen_exprs.append(e) or [series("p", "120")], post_fn=fake_post, quiet_fn=lambda t: False, backup_fn=lambda t: False, event_fn=lambda *a: True)
check("a loki rule reads Loki and posts", rc == 0 and seen_exprs == ["logql"] and len(posts) == 1, str(posts))


def loki_down(expr):
    raise OSError("loki down")


rc, lines, _ = m.evaluate(LOG_RULE, {}, loki_fn=loki_down, post_fn=fake_post, quiet_fn=lambda t: False, backup_fn=lambda t: False, event_fn=lambda *a: True)
check("a failed Loki read fails the run", rc == 1 and any("QUERY FAILED" in x for x in lines), str(lines))
posts.clear()

# 3. A failed post leaves its marker unset, and the next run retries.
posts.clear()
calls = []


def flaky(text):
    calls.append(text)
    return len(calls) > 1


state = {"disk-full{host=a}": {"runs": 2, "posted": False}}
rc, _, state = run(state, [series("a")], post_fn=flaky)
check("a failed post exits non-zero", rc == 1)
check("a failed post leaves the marker unposted", state["disk-full{host=a}"]["posted"] is False)
rc, _, state = run(state, [series("a")], post_fn=flaky)
check("the next run retries and succeeds", rc == 0 and state["disk-full{host=a}"]["posted"] is True)

# 4. A clear needs no post, so a broken post path cannot keep its marker.
state = {"disk-full{host=a}": {"runs": 5, "posted": True}}
rc, _, state = run(state, [], post_fn=lambda t: False)
check("a clear with a broken post path still clears", rc == 0 and "disk-full{host=a}" not in state, str(state))

# 5. A failed query proves nothing: counters stay and nothing resolves.
posts.clear()
state = {"disk-full{host=a}": {"runs": 5, "posted": True}}
rc, lines, state = run(state, [], fail=True)
check("a failed query exits non-zero", rc == 1)
check("a failed query keeps the posted marker and posts nothing", state.get("disk-full{host=a}", {}).get("posted") is True and posts == [], str(posts))

# 6. Every query failing means the store is down: post once, then RESOLVED when it answers.
posts.clear()
state = {}
rc, _, state = run(state, [], fail=True)
check("one failed run does not post the store alert", posts == [])
rc, _, state = run(state, [], fail=True)
check("two failed runs post the store alert once", len(posts) == 1 and "answers no query" in posts[0], str(posts))
rc, _, state = run(state, [], fail=True)
check("no second store alert", len(posts) == 1)
rc, _, state = run(state, [])
check("the store alert resolves silently once it answers", len(posts) == 1, str(posts))

# 6b. With a hub config the evaluator posts to the hub with the severity, and without one it posts to Discord.
import subprocess, tempfile
calls = []
real_run = m.subprocess.run
m.subprocess.run = lambda cmd, check=False: (calls.append(cmd), subprocess.CompletedProcess(cmd, 0))[1]
hub_cfg = tempfile.NamedTemporaryFile(delete=False).name
m.HUB_CURL = hub_cfg
check("a digest goes to the hub as digest", m.digest_post("Lab digest") is True and hub_cfg in calls[-1] and '"severity": "digest"' in calls[-1][-1], str(calls[-1]))
check("a page goes to the hub as page", m.post("FIRING: x") is True and '"severity": "page"' in calls[-1][-1])
check("the hub call fails on an HTTP error (-f)", "-f" in calls[-1])
m.HUB_CURL = hub_cfg + ".missing"
m.post("FIRING: y")
check("without a hub config it posts straight to Discord", m.DISCORD_CURL in calls[-1], str(calls[-1]))
m.subprocess.run = real_run

# 7. --check posts nothing.
posts.clear()
rc, _, new = run({}, [series("a")], rules=[dict(RULES[0], for_runs=1)], mode="check")
check("--check posts nothing", posts == [])

# 7b. The coverage rule must fire on an empty store. count() over nothing returns nothing, so the
# shipped expression needs `or vector(0)`. The evaluator side: the series that `vector(0) < 15`
# returns has no labels, and the evaluator must treat it as one firing series.
import yaml  # noqa: E402

with open(os.path.join(ROOT, "ansible", "roles", "metric-alerts", "defaults", "main.yml")) as fh:
    shipped = yaml.safe_load(fh)["metric_alerts_rules"]
coverage = [r for r in shipped if r["name"] == "coverage"]
check("the shipped coverage rule exists", len(coverage) == 1)
check("the coverage rule falls back to vector(0) so an empty store fires",
      bool(coverage) and "or vector(0)" in coverage[0]["expr"], coverage[0]["expr"] if coverage else "")
names = {r["name"]: r for r in shipped}
check("the Thalamus rules ship", all(n in names for n in ("thalamus-down", "thalamus-unread", "thalamus-no-lane-up", "thalamus-lane-down", "thalamus-hosted-spend-80", "thalamus-coding-stuck", "gpu-metrics-stale", "gpu-metrics-unread", "gpu-hot")))
check("thalamus-no-lane-up reads an empty lane sum as zero, so no lane up fires", "or vector(0)" in names.get("thalamus-no-lane-up", {}).get("expr", ""))
check("thalamus-lane-down leaves the laptop out, because an off laptop is a quiet state", 'lane!="laptop"' in names.get("thalamus-lane-down", {}).get("expr", ""))
check("thalamus-unread watches for an absent series", names.get("thalamus-unread", {}).get("expr", "").startswith("absent("))
check("thalamus-coding-stuck needs coding mode on and over an hour", "thalamus_coding_mode == 1" in names.get("thalamus-coding-stuck", {}).get("expr", "") and "> 3600" in names.get("thalamus-coding-stuck", {}).get("expr", ""))
bare = [r["name"] for r in shipped if "count(" in r["expr"] and "< " in r["expr"] and "vector(0)" not in r["expr"]]
check("no count()-below-threshold rule lacks the empty-store fallback", bare == [], str(bare))
posts.clear()
empty_label = {"metric": {}, "value": [0, "0"]}
cov_rule = [dict(coverage[0], for_runs=1)] if coverage else RULES
rc, _, state = run({}, [empty_label], rules=cov_rule)
check("an empty-label series (zero exporters) posts FIRING", len(posts) == 1 and posts[0].startswith("FIRING"), str(posts))
rc, lines, _ = run({}, [], rules=cov_rule)
check("a rule that returns nothing prints how many it examined", any("examined, 0 firing" in l for l in lines), str(lines))

# 8. End to end: a local store, a curl shim, and the real script. The token must stay out of argv.
answers = {"result": [series("e2e")]}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": answers["result"]}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
tmp = tempfile.mkdtemp()
os.makedirs(os.path.join(tmp, "bin"))
shim = os.path.join(tmp, "bin", "curl")
open(shim, "w").write('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$SHIM_ARGV"\n'
                      'prev=""; for a in "$@"; do [ "$prev" = "-K" ] && cat "$a" >> "$SHIM_CFG"; prev="$a"; done\nexit 0\n')
os.chmod(shim, os.stat(shim).st_mode | stat.S_IEXEC)
open(os.path.join(tmp, "rules.json"), "w").write(json.dumps([dict(RULES[0], for_runs=1)]))
open(os.path.join(tmp, "discord.curl"), "w").write('url = "https://discord.test/x"\nheader = "Authorization: Bot SECRET-TOKEN"\n')
env = dict(os.environ, PATH=os.path.join(tmp, "bin") + ":" + os.environ["PATH"],
           METRIC_ALERTS_PROM="http://127.0.0.1:%d" % server.server_port,
           METRIC_ALERTS_LOKI="http://127.0.0.1:%d" % server.server_port,
           METRIC_ALERTS_QUIET="", METRIC_ALERTS_RULES=os.path.join(tmp, "rules.json"), METRIC_ALERTS_STATE=os.path.join(tmp, "state.json"),
           METRIC_ALERTS_DISCORD=os.path.join(tmp, "discord.curl"),
           SHIM_ARGV=os.path.join(tmp, "argv"), SHIM_CFG=os.path.join(tmp, "cfg"))
r = subprocess.run([sys.executable, SCRIPT], env=env, capture_output=True, text=True)
argv = open(os.path.join(tmp, "argv")).read() if os.path.exists(os.path.join(tmp, "argv")) else ""
check("the real script exits 0 and posts through curl", r.returncode == 0 and "FIRING" in argv, r.stdout + r.stderr + argv)
check("the bot token is absent from curl's argv", "SECRET-TOKEN" not in argv)
check("curl reads the Discord config through -K", "-K " in argv and "SECRET-TOKEN" in open(os.path.join(tmp, "cfg")).read())
check("the state file records the posted series", json.load(open(os.path.join(tmp, "state.json")))["disk-full{host=e2e}"]["posted"] is True)
r = subprocess.run([sys.executable, SCRIPT, "--check"], env=env, capture_output=True, text=True)
check("--check exits 0 and prints the examined count", r.returncode == 0 and "examined 1 rules" in r.stdout, r.stdout)
os.remove(os.path.join(tmp, "argv"))
subprocess.run([sys.executable, SCRIPT], env=env, capture_output=True, text=True)
check("a second run posts nothing while it keeps firing", not os.path.exists(os.path.join(tmp, "argv")))
# 9. Digest routing (design option B): one DM per run, quiet window, flap hold.
DRULES = [{"name": "disk-full", "summary": "Root is over 85 percent", "expr": "x", "for_runs": 1},
          {"name": "memory-low", "summary": "Memory is low", "expr": "x", "for_runs": 1}]
posts.clear()
rc, lines, state = run({}, [series("a"), series("b")], rules=DRULES)
check("two rules firing in one run make one DM", len(posts) == 1 and posts[0].startswith("Lab digest") and posts[0].count("- FIRING") == 4, str(posts))
posts.clear()
rc, lines, state = run({}, [series("a"), series("b")], rules=DRULES[:1])
check("one run with two offenders is one digest DM listing both", len(posts) == 1 and posts[0].count("- FIRING") == 2, str(posts))
check("the digest says how many rules it read", "read 1 rules" in posts[0], posts[0])
posts.clear()
rc, lines, state = run(state, [], rules=DRULES[:1])
check("a clear sends no digest", posts == [], str(posts))
posts.clear()
rc, lines, state = run({}, [series("a")], rules=DRULES[:1], quiet_fn=lambda ts: True)
check("the quiet window holds a digest and sets no marker", posts == [] and state["disk-full{host=a}"]["posted"] is False, str(state))
check("a held digest is not a failure", rc == 0)
rc, lines, state = run(state, [series("a")], rules=DRULES[:1])
check("the digest goes out after the window", len(posts) == 1 and state["disk-full{host=a}"]["posted"] is True)
posts.clear()
rc, lines, state = run({}, [series("a")], rules=[dict(RULES[0], for_runs=1)], quiet_fn=lambda ts: True)
check("a page goes out inside the quiet window", len(posts) == 1 and posts[0].startswith("FIRING"), str(posts))
posts.clear()
rc, lines, state = run({}, [series("a")], rules=DRULES[:1], post_fn=lambda t: False)
check("a failed digest unsets its markers and exits non-zero", rc == 1 and state["disk-full{host=a}"]["posted"] is False, str(state))
# Flap hold: resolves, then fires again inside six hours, so no second DM and no RESOLVED for it.
posts.clear()
rc, _, state = run({}, [series("a")], rules=DRULES[:1])
rc, _, state = run(state, [], rules=DRULES[:1])
n = len(posts)
rc, _, state = run(state, [series("a")], rules=DRULES[:1])
check("a flap inside six hours posts no second FIRING", len(posts) == n, str(posts))
rc, _, state = run(state, [], rules=DRULES[:1])
check("a held flap posts no RESOLVED", len(posts) == n, str(posts))
posts.clear()
NOHOLD = [dict(DRULES[0], flap_hold=False, severity="page")]
rc, _, state = run({}, [series("a")], rules=NOHOLD)
rc, _, state = run(state, [], rules=NOHOLD)
n = len([p for p in posts if "FIRING" in p])
rc, _, state = run(state, [series("a")], rules=NOHOLD)
check("flap_hold false pages again inside six hours", len([p for p in posts if "FIRING" in p]) == n + 1, str(posts))
check("the run says what it sent", any(l.startswith("sent ") for l in run({}, [], rules=DRULES[:1])[1]))
# The shipped rules name a severity from the allowed list.
rules_yaml = yaml.safe_load(open(os.path.join(ROOT, "ansible/roles/metric-alerts/defaults/main.yml")))["metric_alerts_rules"]
for r in rules_yaml:
    if r["name"] in ("vault-audit-watch-stale", "vault-audit-watch-unread"):
        check("%s pages, holds in the backup window and has no flap hold" % r["name"], (r.get("severity"), r.get("backup_hold"), r.get("flap_hold")) == ("page", True, False), str(r))
check("every shipped severity is page, digest or log", all(r.get("severity", "digest") in ("page", "digest", "log") for r in rules_yaml))
# Service probes (PET-958): every probe tier has a rule, a tier that pages is only the core one, and
# an empty or stopped exporter has a rule, so a probe store that reads nothing cannot read green.
prom_defaults = yaml.safe_load(open(os.path.join(ROOT, "ansible/roles/prometheus/defaults/main.yml")))
bb = prom_defaults["prometheus_blackbox_targets"]
by_name = {r["name"]: r for r in rules_yaml}
check("every probe target names a known tier and module",
      all(t["tier"] in ("core", "minor") and t["module"] in ("http_2xx", "http_2xx_insecure", "tcp_connect") for t in bb),
      str([t["service"] for t in bb if t["tier"] not in ("core", "minor")]))
check("probe service names are unique", len({t["service"] for t in bb}) == len(bb))
check("core probes page and minor probes digest",
      by_name["service-down"].get("severity") == "page" and by_name["service-down-minor"].get("severity", "digest") == "digest")
check("an unread probe store pages", by_name["probes-unread"].get("severity") == "page" and "absent(" in by_name["probes-unread"]["expr"])
check("only core targets page", all(t["tier"] == "minor" for t in bb if t["service"] not in {"vault", "authentik-public", "prometheus", "loki", "grafana"}))
check("the coverage rule pages", [r for r in rules_yaml if r["name"] == "coverage"][0].get("severity") == "page")

# PET-1004: a backup_hold page waits out the pve03 backup window, then pages if the series still fires.
posts.clear()
HOLD = [dict(RULES[0], for_runs=1, backup_hold=True)]
def run_b(state, backup, rules):
    q = lambda expr: [series("a")]
    return m.evaluate(rules, state, query_fn=q, post_fn=fake_post, mode="run", quiet_fn=lambda ts: False,
                      backup_fn=lambda ts: backup, event_fn=lambda *a: True)
rc, lines, st = run_b({}, True, HOLD)
check("a backup_hold page waits inside the backup window", posts == [] and st["disk-full{host=a}"]["posted"] is False, str(posts))
rc, lines, st = run_b(st, False, HOLD)
check("the run after the window pages the same series", len(posts) == 1 and st["disk-full{host=a}"]["posted"] is True, str(posts))
posts.clear()
rc, lines, st = run_b({}, True, [dict(HOLD[0], backup_hold=False)])
check("a page without backup_hold still goes out in the window", len(posts) == 1, str(posts))
check("window parser reads 07:40-08:20 UTC", m.in_window(__import__("calendar").timegm((2026, 12, 12, 7, 50, 0)), "07:40-08:20")
      and not m.in_window(__import__("calendar").timegm((2026, 12, 12, 8, 30, 0)), "07:40-08:20"))
check("the backup hold covers a summer run at 07:45 UTC too", m.in_window(__import__("calendar").timegm((2027, 7, 12, 7, 45, 0)), m.BACKUP))
check("host-down and coverage carry backup_hold",
      all([r for r in rules_yaml if r["name"] == n][0].get("backup_hold") for n in ("host-down", "coverage")))

# PET-1004 review: the store-down page also waits out the backup window and the run says so.
posts.clear()
def boom(expr):
    raise RuntimeError("down")
st = {"store{}": {"runs": 1, "posted": False}}
rc, lines, st2 = m.evaluate(RULES, st, query_fn=boom, post_fn=fake_post, mode="run", quiet_fn=lambda ts: False,
                            backup_fn=lambda ts: True, event_fn=lambda *a: True)
check("a store-down page waits inside the backup window", posts == [] and st2["store{}"]["posted"] is False, str(st2))
check("a held page shows in the run output", any("backup window: 1 page held (store)" in l for l in lines), str(lines))
rc, lines, st3 = m.evaluate(RULES, st2, query_fn=boom, post_fn=fake_post, mode="run", quiet_fn=lambda ts: False,
                            backup_fn=lambda ts: False, event_fn=lambda *a: True)
check("the store-down page goes out after the window", len(posts) == 1 and "answers no query" in posts[0], str(posts))

# disk-fills-soon shape (PET-955). No PromQL engine runs here, so these cases pin the three choices that
# quiet the rule, not its evaluation: a 24 h fit (a backup restart swing is a small part of it), a share-of-disk
# guard in place of an absolute 20 GiB floor, and 12 runs. The alert's behaviour on real data is judged live.
import re
import yaml
with open(os.path.join(ROOT, "ansible", "roles", "metric-alerts", "defaults", "main.yml")) as fh:
    shipped = yaml.safe_load(fh)["metric_alerts_rules"]
fills = [r for r in shipped if r["name"] == "disk-fills-soon"]
check("disk-fills-soon is shipped once", len(fills) == 1, str(len(fills)))
if fills:
    r = fills[0]
    e = r["expr"]
    check("disk-fills-soon fits a 24 hour window", "[24h]" in e and "[6h]" not in e, e)
    check("disk-fills-soon guards on a share of the disk, not 20 GiB",
          re.search(r"node_filesystem_size_bytes", e) is not None and "20 * 1024" not in e and "< 0.25" in e, e)
    check("disk-fills-soon needs 12 runs", r["for_runs"] == 12, str(r["for_runs"]))

server.shutdown()

print("\n%d failure(s)" % len(failures))
sys.exit(1 if failures else 0)
