#!/usr/bin/env python3
"""Test environments/offsite-watchdog/lambda/handler.py (PET-722) without AWS or Discord.

The watchdog's failures are silent ones: a heartbeat that any caller can forge, a marker
written for a post that never arrived, a fresh deploy that pages at once, a missed
heartbeat that nobody hears. This drives the real handler against a fake store, a fake
probe and a fake Discord.

Run:  python3 scripts/test-offsite-watchdog.py
"""
import importlib.util
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
spec = importlib.util.spec_from_file_location(
    "handler", os.path.join(ROOT, "environments", "offsite-watchdog", "lambda", "handler.py"))
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + detail))
    if not ok:
        failures.append(name)


class Store:
    def __init__(self):
        self.items = {}

    def get(self, key):
        return self.items.get(key)

    def put(self, key, **fields):
        self.items[key] = fields

    def secret(self, name):
        return {"/token": "bot-token", "/channel": "42", "/beat": "s3cret"}[name]


def configure(checks=()):
    os.environ.update(PARAM_DISCORD_TOKEN="/token", PARAM_DISCORD_CHANNEL="/channel", PARAM_HEARTBEAT="/beat", HEARTBEAT_MAX_AGE="900",
                      FAIL_THRESHOLD="2", DAILY_HOUR_UTC="12", CHECKS=json.dumps(list(checks)))


T0 = 1_800_000_000  # 2027-01-15 08:00 UTC, before the daily hour
posts, fail_on = [], []


def post_fn(target, text):
    if any(f in text for f in fail_on):
        raise OSError("discord unreachable")
    posts.append(text)


def run(store, now, probe_fn=lambda c: (200, None)):
    return h.run_checks(store, now, probe_fn=probe_fn, post_fn=post_fn)


# 1. Heartbeat auth.
configure()
s = Store()
ev = {"requestContext": {"http": {}}, "headers": {"X-Heartbeat-Secret": "wrong"}}
check("a wrong secret gets 403 and records nothing",
      h.handler(ev, None, store=s, now=T0)["statusCode"] == 403 and s.get("heartbeat") is None)
ev["headers"] = {}
check("no secret gets 403", h.handler(ev, None, store=s, now=T0)["statusCode"] == 403)
ev["headers"] = {"x-heartbeat-secret": "s3cret"}
check("the right secret records the time",
      h.handler(ev, None, store=s, now=T0)["statusCode"] == 200 and s.get("heartbeat")["ts"] == T0)

# 2. A fresh deploy arms the heartbeat and does not page.
s = Store()
run(s, T0)
run(s, T0 + 300)
check("a first run with no heartbeat posts nothing", posts == [])

# 3. A missed heartbeat pages once after the threshold, then recovers once.
s = Store()
s.put("heartbeat", ts=T0)
posts.clear()
run(s, T0 + 1000)  # age 1000 > 900: fail 1
check("one stale run posts nothing", posts == [])
run(s, T0 + 1300)  # fail 2
check("two stale runs post one DOWN", len(posts) == 1 and posts[0].startswith("DOWN: lab-heartbeat"))
run(s, T0 + 1600)
check("a third stale run does not repeat", len(posts) == 1)
s.put("heartbeat", ts=T0 + 1650)
run(s, T0 + 1700)
check("a fresh heartbeat posts no RECOVERED, and clears the DOWN marker", len(posts) == 1 and not s.get("state#lab-heartbeat")["posted"], str(posts))
run(s, T0 + 2000)
check("a healthy run posts nothing", len(posts) == 1)

# 3b. A recovery beat that carries the lab's outage note goes to the log, not Discord, and consumes the note once (PET-907).
configure()
s = Store()
s.put("heartbeat", ts=T0)
posts.clear()
run(s, T0 + 1000)
run(s, T0 + 1300)
ev = {"requestContext": {"http": {}}, "headers": {
    "x-heartbeat-secret": "s3cret", "x-outage-note": "first=%d;missed=30;err=curl_(28)_Resolving_timed_out" % (T0 + 100)}}
h.handler(ev, None, store=s, now=T0 + 3900)
run(s, T0 + 4200)  # the check runs 5 min after the recovery beat
check("a recovery after a noted outage posts nothing and consumes the note",
      len(posts) == 1 and posts[0].startswith("DOWN") and int(s.get("outage-note")["missed"]) == 0, str(posts))
bad = {"requestContext": {"http": {}}, "headers": {"x-heartbeat-secret": "s3cret", "x-outage-note": "garbage"}}
check("a malformed note is dropped, not an error", h.handler(bad, None, store=Store(), now=T0)["statusCode"] == 200)
s.put("heartbeat", ts=T0 + 9000)
posts.clear()
s.put("state#lab-heartbeat", fails=2, posted=True)
run(s, T0 + 9010)
check("a recovery posts nothing", posts == [], str(posts))

# 3d. A note from a short interruption that never reached DOWN must not explain a later outage.
s = Store()
s.put("heartbeat", ts=T0)
posts.clear()
short = {"requestContext": {"http": {}}, "headers": {
    "x-heartbeat-secret": "s3cret", "x-outage-note": "first=%d;missed=2;err=curl_(6)_dns" % (T0 + 10)}}
h.handler(short, None, store=s, now=T0 + 300)
run(s, T0 + 310)  # healthy, not posted: the note is cleared
s.put("heartbeat", ts=T0 + 320)
run(s, T0 + 1500)
run(s, T0 + 1800)  # power loss: DOWN
s.put("heartbeat", ts=T0 + 2000)
run(s, T0 + 2100)
check("a stale note is not reused for a later outage",
      int(s.get("outage-note")["missed"]) == 0 and not any(p.startswith("RECOVERED") for p in posts), str(posts))

# 3c. Every run prints one JSON line per check.
import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    run(Store(), T0)
lines = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.startswith("{") and "_aws" not in ln]
check("each run logs one JSON line per check", len(lines) == 1 and lines[0]["check"] == "lab-heartbeat" and "up" in lines[0], buf.getvalue())

# 4. A failed post raises, leaves its marker unset, and does not block another target's marker.
configure([{"name": "alpha", "url": "https://a.test/"}, {"name": "bravo", "url": "https://b.test/"}])
s = Store()
s.put("heartbeat", ts=T0)
posts.clear()
down = lambda c: (0, None)
run(s, T0 + 100, down)
fail_on[:] = ["DOWN: alpha"]
try:
    run(s, T0 + 200, down)
    raised = False
except RuntimeError:
    raised = True
check("a failed post raises", raised)
check("the failed post's marker stays unset", s.get("state#alpha")["posted"] is False)
check("another target's marker is still written", s.get("state#bravo")["posted"] is True)
fail_on.clear()
run(s, T0 + 300, down)
check("the next run retries only the failed post",
      [p for p in posts if p.startswith("DOWN: alpha")] != [] and
      len([p for p in posts if p.startswith("DOWN: bravo")]) == 1)

# 5. Certificate expiry reads as down.
configure([{"name": "tls", "url": "https://t.test/", "min_cert_days": 14}])
s = Store()
s.put("heartbeat", ts=T0)
posts.clear()
run(s, T0 + 10, lambda c: (200, 5))
run(s, T0 + 20, lambda c: (200, 5))
check("a certificate under the limit posts DOWN", len(posts) == 1 and "certificate expires in 5 days" in posts[0])

# 6. No daily "alive" line: a healthy day posts nothing.
configure()
s = Store()
noon = T0 + 4 * 3600 + 60
s.put("heartbeat", ts=noon)
posts.clear()
run(s, noon)
run(s, noon + 300)
check("a healthy day past the old daily hour posts nothing", posts == [], str(posts))

# 7. The heartbeat alert goes out before any probe starts, and probes run in parallel.
configure([{"name": "slow%d" % i, "url": "https://s%d.test/" % i} for i in range(4)])
s = Store()
s.put("heartbeat", ts=T0)
s.put("state#lab-heartbeat", fails=1, posted=False)
posts.clear()
events = []
import threading
import time as _time
gate = threading.Barrier(4, timeout=5)


def slow_probe(c):
    events.append("probe-start:%d" % len(posts))
    gate.wait()  # all four must be in flight at once, or this raises
    return 0, None


run(s, T0 + 2000, slow_probe)
check("the heartbeat DOWN posts before any probe starts", events[0] == "probe-start:1", str(events))
check("probes run in parallel", len(events) == 4)

# 8. A certificate check uses the URL's own port.
check("host_port reads a nonstandard port", h.host_port("https://example.test:32400/x") == ("example.test", 32400))
check("host_port defaults to 443", h.host_port("https://example.test/x") == ("example.test", 443))

# 9. A post is a bot request into the DM channel: the URL, the Authorization header and a Discord
# User-Agent. Discord answers 403 to a request without them, and a 403 is a silent missed alert.
sent = []


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


h.urllib.request.urlopen = lambda req, timeout=None: sent.append(req) or _Resp()
h.discord(("bot-token", "42"), "hello")
req = sent[0]
check("the post goes to the DM channel's messages URL", req.full_url == "https://discord.com/api/v10/channels/42/messages", req.full_url)
check("the post carries the bot Authorization header", req.get_header("Authorization") == "Bot bot-token")
check("the post carries a DiscordBot User-Agent", req.get_header("User-agent", "").startswith("DiscordBot ("))
check("the post body is the message", json.loads(req.data) == {"content": "hello"})

# 10. Lab events land in CloudWatch Logs, behind the heartbeat secret, with a capped body.
import io
from contextlib import redirect_stdout


def events_req(body, secret="s3cret"):
    return {"requestContext": {"http": {"path": "/events"}}, "headers": {"x-heartbeat-secret": secret}, "body": body}


configure()
s = Store()
out = io.StringIO()
with redirect_stdout(out):
    bad = h.handler(events_req("[]", secret="wrong"), None, store=s, now=T0)
    good = h.handler(events_req(json.dumps([{"id": "e1", "ts": "t", "source": "vault", "level": "warn", "msg": "sealed", "token": "leak"}, 7])), None, store=s, now=T0)
    big = h.handler(events_req("[" + "1," * 9000 + "1]"), None, store=s, now=T0)
    notlist = h.handler(events_req("{}"), None, store=s, now=T0)
lines = [json.loads(x) for x in out.getvalue().splitlines()]
check("events with a wrong secret get 403 and write nothing", bad["statusCode"] == 403)
check("events: one valid event written, the non-object skipped", json.loads(good["body"]) == {"written": 1, "received": 2}, good["body"])
check("events keep only allow-listed fields", lines == [{"lab_event": {"id": "e1", "ts": "t", "source": "vault", "level": "warn", "msg": "sealed"}}], str(lines))
check("an oversize body gets 413", big["statusCode"] == 413)
check("a body that is not a list gets 400", notlist["statusCode"] == 400)
check("/events does not record a heartbeat", s.get("heartbeat") is None)

# 11. Each run emits metrics the alarms read, including one per check.
configure([{"name": "pdlab", "url": "https://pdlab.test"}])
s = Store()
out = io.StringIO()
with redirect_stdout(out):
    run(s, T0)
emfs = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{") and "_aws" in x]
names = [m["Name"] for e in emfs for m in e["_aws"]["CloudWatchMetrics"][0]["Metrics"]]
check("a run emits HeartbeatAgeSeconds and CheckUp per check", names == ["HeartbeatAgeSeconds", "CheckUp", "CheckUp"], str(names))
check("CheckUp carries its Check dimension", [e.get("Check") for e in emfs] == [None, "lab-heartbeat", "pdlab"])

# PET-1004: the plan guard in offsite-watchdog-apply.sh passes a Lambda code update and nothing else.
import subprocess, tempfile
_guard = os.path.join(os.path.dirname(os.path.abspath(__file__)), "offsite-watchdog-apply.sh")
_env = dict(os.environ, AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", VAULT_TOKEN="x", BOUNDARY_ARN="x", TF_VAR_budget_alert_emails="[]")
def _gate(plan):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(plan, fh)
    r = subprocess.run(["bash", _guard, "guard-test", fh.name], env=_env, capture_output=True, text=True)
    os.unlink(fh.name)
    return r.returncode, r.stdout
_fn = lambda b, a, acts=("update",): {"address": "aws_lambda_function.fn", "change": {"actions": list(acts), "before": b, "after": a, "after_unknown": {}}}
rc, out = _gate({"resource_changes": [_fn({"source_code_hash": "a", "timeout": 3}, {"source_code_hash": "b", "timeout": 3}), {"address": "aws_dynamodb_table.t", "change": {"actions": ["no-op"]}}]})
check("the apply guard passes a code-hash-only update", rc == 0 and "1 with a change, 0 refused" in out, out)
rc, out = _gate({"resource_changes": [_fn({"source_code_hash": "a", "timeout": 3}, {"source_code_hash": "b", "timeout": 30})]})
check("the apply guard refuses another changed attribute", rc == 1 and "timeout differs" in out, out)
rc, out = _gate({"resource_changes": [_fn({}, {}, ("delete", "create"))]})
check("the apply guard refuses a replace", rc == 1 and "delete+create" in out, out)
rc, out = _gate({"resource_changes": [{"address": "aws_iam_role.r", "change": {"actions": ["create"]}}]})
check("the apply guard refuses any other resource", rc == 1 and "aws_iam_role.r" in out, out)
rc, out = _gate({"resource_changes": []})
check("the apply guard refuses a plan that read nothing", rc == 1 and "compared nothing" in out, out)
rc, out = _gate({"resource_changes": [_fn({"source_code_hash": "a"}, {"source_code_hash": "b"})], "action_invocations": [{"address": "action.x"}]})
check("the apply guard refuses an action invocation", rc == 1 and "action_invocations" in out, out)
_imp = _fn({"source_code_hash": "a"}, {"source_code_hash": "b"}); _imp["change"]["importing"] = {"id": "x"}
rc, out = _gate({"resource_changes": [_imp]})
check("the apply guard refuses an import", rc == 1 and "import" in out, out)
_nest = _fn({"environment": [{"variables": {"A": "1"}}]}, {"environment": [{"variables": {"A": "2"}}]}); _nest["change"]["after_unknown"] = {"environment": [{"variables": {"A": True}}]}
rc, out = _gate({"resource_changes": [_nest]})
check("the apply guard refuses an unknown value outside the code-hash keys", rc == 1 and "environment" in out, out)
_real = _fn({"source_code_hash": "a", "last_modified": "t0", "environment": [{"variables": {"A": "1"}}]}, {"source_code_hash": "b", "last_modified": None, "environment": [{"variables": {"A": "1"}}]})
_real["change"]["after_unknown"] = {"last_modified": True, "environment": [{"variables": {}}]}
rc, out = _gate({"resource_changes": [_real]})
check("the apply guard passes the real plan shape: an unknown last_modified and empty unknown containers", rc == 0 and "0 refused" in out, out)
_sub = {"address": 'aws_sns_topic_subscription.alarm_email["someone@example.com"]', "change": {"actions": ["create"]}}
rc, out = _gate({"resource_changes": [_sub]})
check("the apply guard refuses a subscription change and never prints the instance key", rc == 1 and "aws_sns_topic_subscription.alarm_email" in out and "someone@example.com" not in out, out)
import stat, shutil
_bin = tempfile.mkdtemp()
with open(os.path.join(_bin, "terraform"), "w") as fh:
    fh.write('#!/usr/bin/env bash\ncase "$1" in init) exit 0;; plan) echo "Error: refresh aws_sns_topic_subscription.alarm_email[\\"someone@example.com\\"] denied" >&2; exit 1;; *) exit 0;; esac\n')
os.chmod(os.path.join(_bin, "terraform"), 0o755)
_r = subprocess.run(["bash", _guard], env=dict(_env, PATH=_bin + os.pathsep + os.environ["PATH"]), capture_output=True, text=True, cwd=_bin)
check("a failed plan prints neither stdout nor stderr from terraform", _r.returncode == 1 and "someone@example.com" not in _r.stdout + _r.stderr and "ABORT" in _r.stdout, _r.stdout + _r.stderr)
shutil.rmtree(_bin)

# PET-1004: LAMBDA_ONLY applies a targeted plan only, and only when the guard passes that plan.
_code = {"resource_changes": [_fn({"source_code_hash": "a"}, {"source_code_hash": "b"})]}
def _lambda_only(full, targeted, only="true"):
    d = tempfile.mkdtemp()
    for n, p in (("full", full), ("targeted", targeted)):
        with open(os.path.join(d, n + ".json"), "w") as fh:
            json.dump(p, fh)
    with open(os.path.join(d, "terraform"), "w") as fh:
        fh.write("""#!/usr/bin/env bash
d="$(dirname "$0")"
echo "$*" >>"$d/calls"
case "$1" in
  plan) kind=full; [[ "$*" == *-target=aws_lambda_function.fn* ]] && kind=targeted
        out=""; for a in "$@"; do case "$a" in -out=*) out="${a#-out=}";; esac; done
        [ -n "$out" ] || exit 0
        echo "$kind" >"$out"; exit 2;;
  show) cat "$d/$(cat "$3").json";;
  apply) cp "${@: -1}" "$d/applied";;
esac
""")
    os.chmod(os.path.join(d, "terraform"), 0o755)
    r = subprocess.run(["bash", _guard], env=dict(_env, LAMBDA_ONLY=only, PATH=d + os.pathsep + os.environ["PATH"]), capture_output=True, text=True, cwd=d)
    applied = os.path.join(d, "applied")
    what = open(applied).read().strip() if os.path.exists(applied) else None
    shutil.rmtree(d)
    return r.returncode, r.stdout, what
_more = {"resource_changes": _code["resource_changes"] + [_sub]}
rc, out, what = _lambda_only(_more, _code)
check("lambda-only reports the full plan and applies the targeted one", rc == 0 and what == "targeted" and "stays unapplied" in out and "2 with a change, 1 refused" in out, out)
rc, out, what = _lambda_only(_more, _more)
check("lambda-only refuses a targeted plan that is more than code", rc == 1 and what is None and "ABORT" in out, out)
rc, out, what = _lambda_only(_more, _code, only="false")
check("without lambda-only a wider plan is still refused", rc == 1 and what is None and "ABORT" in out, out)

print("\n%d failure(s)" % len(failures))
sys.exit(1 if failures else 0)
