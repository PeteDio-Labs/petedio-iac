#!/usr/bin/env python3
"""Test environments/offsite-watchdog/lambda/failover.py (PET-936) without AWS or Cloudflare.

Run:  python3 scripts/test-failover-switch.py
"""
import importlib.util
import json
import os
import sys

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
    def __init__(self):
        self.items = {}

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
    os.environ.update(LAB_CNAME=LAB, AWS_CNAME=AWS, RECORD_NAME="auth.pdlab.dev", PARAM_CF="/cf", ALARM_NAME="petedio-watchdog-lab-dark",
                      AWS_PROBE_URL="https://auth-aws.example/", MIN_DWELL_S="600", TABLE="t")


def sns(name, state):
    return {"Records": [{"Sns": {"Message": json.dumps({"AlarmName": name, "NewStateValue": state})}}]}


def run(event, cf=None, store=None, now=1_000_000, probe=lambda u: 302):
    cf, store = cf or CF(), store or Store()
    try:
        return f.handler(event, None, store=store, now=lambda: now, probe=probe, cf=cf), cf, store
    except RuntimeError as e:
        return e, cf, store


configure()
ALARM = "petedio-watchdog-lab-dark"

r, cf, st = run(sns(ALARM, "ALARM"))
check("ALARM moves the record to AWS", r["decision"] == "switched" and cf.content == AWS and st.items[f.STATE_ID]["side"] == "aws")
check("it patched the one record and read it back", [c[0] for c in cf.calls] == ["GET", "PATCH", "GET"])

r, cf, st = run(sns(ALARM, "OK"), CF(AWS))
check("OK moves the record back to the Lab", r["decision"] == "switched" and cf.content == LAB)

r, cf, _ = run(sns("petedio-watchdog-check-x", "ALARM"))
check("another alarm is ignored and touches nothing", r["decision"] == "ignored" and cf.calls == [])

r, cf, _ = run(sns(ALARM, "INSUFFICIENT_DATA"))
check("INSUFFICIENT_DATA is ignored", r["decision"] == "ignored" and cf.calls == [])

r, cf, _ = run({"junk": 1})
check("a malformed event is ignored", r["decision"] == "ignored")

r, cf, _ = run(sns(ALARM, "ALARM"), CF(AWS))
check("already on the target is a no-op", r["decision"] == "noop" and [c[0] for c in cf.calls] == ["GET"])

r, cf, _ = run(sns(ALARM, "ALARM"), CF("zzzz.cfargotunnel.com"))
check("a record on neither side is refused, unchanged", isinstance(r, RuntimeError) and "PATCH" not in [c[0] for c in cf.calls])

r, cf, _ = run(sns(ALARM, "ALARM"), CF(records=0))
check("no record, or more than one, is an error", isinstance(r, RuntimeError))
r, cf, _ = run(sns(ALARM, "ALARM"), CF(records=2))
check("two records is an error", isinstance(r, RuntimeError))

r, cf, _ = run(sns(ALARM, "ALARM"), probe=lambda u: 0)
check("a dead AWS side is never switched to", r["decision"] == "refused" and cf.content == LAB)
r, cf, _ = run(sns(ALARM, "ALARM"), probe=lambda u: 500)
check("a 500 from the AWS side is refused", r["decision"] == "refused")

st = Store(); st.put(f.STATE_ID, side="aws", at=999_800)
r, cf, _ = run(sns(ALARM, "OK"), CF(AWS), st, now=1_000_000)
check("a flip inside the dwell is held", r["decision"] == "held" and cf.content == AWS)
r, cf, _ = run({"action": "switch", "to": "lab", "drill": True}, CF(AWS), st, now=1_000_000)
check("a drill ignores the dwell", r["decision"] == "switched" and r["drill"] is True)

r, cf, _ = run({"action": "switch", "to": "mars"})
check("an invalid direct target is ignored", r["decision"] == "ignored")

r, cf, _ = run(sns(ALARM, "ALARM"), CF(readback=LAB))
check("a read-back that differs raises", isinstance(r, RuntimeError) and "read back" in str(r))

os.environ["AWS_CNAME"] = LAB
r, _, _ = run(sns(ALARM, "ALARM"))
check("identical sides are refused", isinstance(r, RuntimeError))
os.environ["AWS_CNAME"] = "evil.example.com"
r, _, _ = run(sns(ALARM, "ALARM"))
check("a non-tunnel target is refused", isinstance(r, RuntimeError))
configure()

import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    run(sns(ALARM, "ALARM"))
check("the log line never holds the token", "tok" not in buf.getvalue().replace("failover_event", "").replace("lab-dark", "") and '"switched"' in buf.getvalue())

print(f"ran {ran} checks; {len(failures)} failed")
sys.exit(1 if failures or ran < 18 else 0)
