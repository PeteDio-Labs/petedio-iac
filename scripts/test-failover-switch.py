#!/usr/bin/env python3
"""Test environments/offsite-watchdog/lambda/failover.py (PET-936) without AWS or Cloudflare.

The design rules under test: level-triggered ticks, a health proof that does not go through Cloudflare
Access, manual failback, and a signal when the switch cannot act.

Run:  python3 scripts/test-failover-switch.py
"""
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
spec = importlib.util.spec_from_file_location(
    "failover", os.path.join(ROOT, "environments", "offsite-watchdog", "lambda", "failover.py"))
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)

LAB, AWS = "aaaa.cfargotunnel.com", "bbbb.cfargotunnel.com"
failures = []
ran = 0


def check(name, ok, detail=""):
    global ran
    ran += 1
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + detail))
    if not ok:
        failures.append(name)


class Store:
    def __init__(self, beat_age=None, now=1_000_000):
        self.items = {}
        if beat_age is not None:
            self.items["heartbeat"] = {"ts": now - beat_age}

    def get(self, k):
        return self.items.get(k)

    def put(self, k, **kw):
        self.items[k] = kw

    def secret(self, _n):
        return json.dumps({"api_token": "tok", "zone_id": "z" * 32})


class CF:
    def __init__(self, content=LAB, records=1, readback=None):
        self.content, self.records, self.readback, self.calls = content, records, readback, []

    def __call__(self, method, path, token, body=None, timeout=20):
        assert token == "tok"
        self.calls.append((method, path.split("?")[0], body))
        if method == "GET" and "?" in path:
            assert "name=auth.pdlab.dev" in path and "type=CNAME" in path
            return {"result": [{"id": "r1", "content": self.content}] * self.records}
        if method == "PATCH":
            self.content = body["content"]
            return {"result": {}}
        return {"result": {"content": self.readback or self.content}}


def configure():
    os.environ.update(LAB_CNAME=LAB, AWS_CNAME=AWS, RECORD_NAME="auth.pdlab.dev", PARAM_CF="/cf", HEARTBEAT_MAX_AGE="900",
                      STATUS_MAX_AGE_S="600", TABLE="t")


NOW = 1_000_000
TICK = {"source": "aws.events"}
OK = lambda t: (True, "fine")  # noqa: E731
BAD = lambda t: (False, "host down")  # noqa: E731


def run(event, cf=None, store=None, health=OK, alive=lambda: False, now=NOW):
    cf, store = cf or CF(), store or Store(beat_age=0)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            r = f.handler(event, None, store=store, now=lambda: now, cf=cf, health=health, alive=alive)
    except RuntimeError as e:
        r = e
    return r, cf, store, buf.getvalue()


def metrics(out):
    for line in out.splitlines():
        if line.startswith('{"_aws"'):
            d = json.loads(line)
            return {k: v for k, v in d.items() if k != "_aws"}
    return {}


import contextlib, io  # noqa: E402

configure()
DARK = 2000  # seconds, past the 900 s limit

# a live Lab
r, cf, st, out = run(TICK, store=Store(beat_age=60))
check("a live Lab changes nothing", r["decision"] == "lab-alive" and cf.content == LAB and [c[0] for c in cf.calls] == ["GET"])
check("a live Lab emits no stuck signal", metrics(out) == {"FailoverStuck": 0, "FailbackNeeded": 0})

# dark once, then twice
st = Store(beat_age=DARK)
r, cf, st, out = run(TICK, store=st)
check("a dark Lab on the first tick only waits", r["decision"] == "waiting" and cf.content == LAB)
r, cf, st, out = run(TICK, cf=cf, store=st)
check("a dark Lab on the second tick moves the record to AWS", r["decision"] == "switched" and cf.content == AWS and st.items[f.STATE_ID]["side"] == "aws")
check("the switch patched one record and read it back", [c[0] for c in cf.calls][-3:] == ["GET", "PATCH", "GET"])

# a recovered heartbeat resets the count
st = Store(beat_age=DARK)
run(TICK, store=st)
st.items["heartbeat"] = {"ts": NOW - 10}
run(TICK, store=st)
check("a heartbeat between two dark ticks resets the count", st.items[f.STATE_ID]["dark_ticks"] == 0)

# the AWS host is not healthy: stuck, and retried
st = Store(beat_age=DARK); st.put(f.STATE_ID, side="lab", at=0, reason="", drill=False, dark_ticks=1)
r, cf, st, out = run(TICK, store=st, health=BAD)
check("a dark Lab with an unhealthy AWS host is stuck, never switched", r["decision"] == "stuck" and cf.content == LAB)
check("stuck emits the metric the alarm reads", metrics(out).get("FailoverStuck") == 1)
r, cf, st, out = run(TICK, cf=cf, store=st, health=OK)
check("the next tick retries and switches once the host is healthy", r["decision"] == "switched" and cf.content == AWS)

# manual failback
st = Store(beat_age=60)
r, cf, st, out = run(TICK, cf=CF(AWS), store=st)
check("a live Lab with the record on AWS does NOT move it back", r["decision"] == "lab-alive" and cf.content == AWS)
check("it emits FailbackNeeded", metrics(out).get("FailbackNeeded") == 1)
r, cf, _, _ = run({"action": "switch", "to": "lab"}, cf=CF(AWS))
check("a switch to the Lab without confirm_lab is refused", r["decision"] == "refused" and cf.content == AWS and cf.calls == [])
r, cf, _, _ = run({"action": "switch", "to": "lab", "confirm_lab": "yes"}, cf=CF(AWS))
check("confirm_lab must be true, not just present", r["decision"] == "refused")
r, cf, _, _ = run({"action": "switch", "to": "lab", "confirm_lab": True, "drill": True}, cf=CF(AWS))
check("a confirmed switch to the Lab moves the record", r["decision"] == "switched" and cf.content == LAB and r["drill"] is True)

# direct switch to AWS needs host proof
r, cf, _, _ = run({"action": "switch", "to": "aws", "drill": True}, health=BAD)
check("a drill to AWS is refused when the host is not healthy", r["decision"] == "refused" and cf.content == LAB)
r, cf, _, _ = run({"action": "switch", "to": "aws", "drill": True})
check("a drill to AWS works when the host is healthy", r["decision"] == "switched" and cf.content == AWS)
r, cf, _, _ = run({"action": "switch", "to": "aws"}, cf=CF(AWS))
check("already on the target is a no-op", r["decision"] == "noop")
r, cf, _, _ = run({"action": "switch", "to": "mars"})
check("an invalid target is ignored", r["decision"] == "ignored" and cf.calls == [])

# the proof of AWS health
class S3Store(Store):
    def __init__(self, status):
        super().__init__(); self.status = status

    def status_object(self):
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


def stamp_at(age):
    return datetime.fromtimestamp(NOW - age, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def iso(age):
    return datetime.fromtimestamp(NOW - age, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


good = {"checked_at": iso(60), "phase": "ok", "server_health": "healthy", "restored_stamp": "20261205T120000Z"}
check("a fresh healthy status passes", f.aws_host_health(S3Store(good), NOW)[0])
check("a stale status fails", not f.aws_host_health(S3Store({**good, "checked_at": iso(5000)}), NOW)[0])
check("an unhealthy server fails", not f.aws_host_health(S3Store({**good, "server_health": "unhealthy"}), NOW)[0])
check("a copy older than two days is refused", not f.aws_host_health(S3Store({**good, "restored_stamp": stamp_at(3 * 86400)}), NOW)[0])
check("a copy under two days old passes", f.aws_host_health(S3Store({**good, "restored_stamp": stamp_at(86400)}), NOW)[0])
check("a restored_stamp that is not a time fails", not f.aws_host_health(S3Store({**good, "restored_stamp": "abc"}), NOW)[0])
check("a waiting host fails", not f.aws_host_health(S3Store({**good, "phase": "waiting"}), NOW)[0])
check("a host with no restored copy fails", not f.aws_host_health(S3Store({**good, "restored_stamp": ""}), NOW)[0])
check("an unreadable status fails", not f.aws_host_health(S3Store(OSError("denied")), NOW)[0])

# F1: a dark heartbeat alone is not enough
st = Store(beat_age=DARK); st.put(f.STATE_ID, side="lab", at=0, reason="", drill=False, dark_ticks=1)
r, cf, st, out = run(TICK, store=st, alive=lambda: True)
check("a dark heartbeat with Authentik answering never switches", r["decision"] == "authentik-alive" and cf.content == LAB)
check("and it resets the dark count", st.items[f.STATE_ID]["dark_ticks"] == 0)

# F3: a manual failback holds
r, cf, st, out = run({"action": "switch", "to": "lab", "confirm_lab": True}, cf=CF(AWS), store=Store(beat_age=DARK))
check("a manual failback sets a hold", r["decision"] == "switched" and st.items[f.STATE_ID]["hold_until"] > NOW)
st.items[f.STATE_ID]["dark_ticks"] = 5
r, cf, st, out = run(TICK, cf=cf, store=st)
check("a dark heartbeat does not undo the manual failback", r["decision"] == "held" and cf.content == LAB)
r, cf, st, out = run(TICK, cf=cf, store=st, now=NOW + 7 * 3600)
check("the hold ends after its time", r["decision"] == "waiting" or r["decision"] == "switched")
st2 = Store(beat_age=DARK); st2.put(f.STATE_ID, side="lab", at=0, reason="", drill=False, dark_ticks=0, hold_until=NOW + 9999)
st2.items["heartbeat"] = {"ts": NOW - 5}
run(TICK, store=st2)
check("a live heartbeat clears the hold", st2.items[f.STATE_ID]["hold_until"] == 0)

# record safety
r, cf, _, _ = run({"action": "switch", "to": "aws"}, cf=CF("zzzz.cfargotunnel.com"))
check("a record on neither side is refused, unchanged", isinstance(r, RuntimeError) and "PATCH" not in [c[0] for c in cf.calls])
r, cf, _, _ = run({"action": "switch", "to": "aws"}, cf=CF(records=0))
check("no record is an error", isinstance(r, RuntimeError))
r, cf, _, _ = run({"action": "switch", "to": "aws"}, cf=CF(records=2))
check("two records is an error", isinstance(r, RuntimeError))
r, cf, _, _ = run({"action": "switch", "to": "aws"}, cf=CF(readback=LAB))
check("a read-back that differs raises", isinstance(r, RuntimeError) and "read back" in str(r))
os.environ["AWS_CNAME"] = LAB
r, *_ = run({"action": "switch", "to": "aws"})
check("identical sides are refused", isinstance(r, RuntimeError))
os.environ["AWS_CNAME"] = "evil.example.com"
r, *_ = run({"action": "switch", "to": "aws"})
check("a non-tunnel target is refused", isinstance(r, RuntimeError))
configure()

# other events
r, cf, _, _ = run({"Records": [{"Sns": {"Message": "{}"}}]})
check("an SNS message is ignored now: the tick decides", r["decision"] == "ignored" and cf.calls == [])
r, *_ = run(TICK, store=Store())
check("a tick before any heartbeat exists is ignored", r["decision"] == "ignored")

r, cf, st, out = run({"action": "switch", "to": "aws", "drill": True})
check("the log never holds the token", "tok" not in out.replace("failover_event", "") and '"switched"' in out)

print(f"ran {ran} checks; {len(failures)} failed")
sys.exit(1 if failures or ran < 36 else 0)
