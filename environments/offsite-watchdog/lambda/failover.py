"""Failover switch for auth.pdlab.dev (PET-936).

Moves one Cloudflare DNS record between the Lab tunnel and the AWS tunnel. It runs in AWS, not on
the Lab runner, because a Lab outage takes the runner down too.

Two entry paths:

- an SNS message from the `lab-dark` CloudWatch alarm: ALARM moves the record to AWS, and OK moves
  it back to the Lab. A message for any other alarm is ignored;
- a direct invoke with {"action": "switch", "to": "aws" | "lab", "drill": true}, which is the
  recorded drill and the rollback. The caller needs lambda:InvokeFunction, which is the gate.

Safety rules, each tested in scripts/test-failover-switch.py:

- it edits one record: type CNAME and the exact name in RECORD_NAME. It never creates or deletes;
- it reads the record first and refuses when the content matches neither side;
- it refuses to move to AWS while the AWS side does not answer;
- it holds a flip for MIN_DWELL_S after the last one, unless the call is a drill;
- it reads the record back after the write and raises when the content differs;
- it logs one `failover_event` JSON line for each decision, and never the token.

Standard library plus boto3, which the Lambda runtime provides.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

CF_API = "https://api.cloudflare.com/client/v4"
STATE_ID = "failover-authentik"
CNAME = re.compile(r"^[a-z0-9-]+\.cfargotunnel\.com$")
UP_CODES = {200, 301, 302, 401, 403}  # Access answers 302 or 403 for a name that is up


def _env(name, default=None):
    return os.environ.get(name, default)


class AwsStore:
    """DynamoDB for state, SSM for the Cloudflare secret. Replaced by a fake in the tests."""

    def __init__(self):
        import boto3

        self._table = boto3.resource("dynamodb").Table(_env("TABLE"))
        self._ssm = boto3.client("ssm")

    def get(self, key):
        return self._table.get_item(Key={"id": key}).get("Item")

    def put(self, key, **fields):
        self._table.put_item(Item={"id": key, **fields})

    def secret(self, name):
        return self._ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - stop at the first answer
        return None


def http_status(url, timeout=10):
    """The status code of a GET, without following redirects. 0 means no answer."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "petedio-failover/1"}), timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001 - any failure to answer is "down"
        return 0


def cf_call(method, path, token, body=None, timeout=20):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        CF_API + path, data=data, method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Cloudflare answered {method} {path.split('?')[0]} with HTTP {e.code}") from None


def log(**fields):
    print(json.dumps({"failover_event": True, **fields}, sort_keys=True))


def _sides():
    lab, aws = _env("LAB_CNAME", ""), _env("AWS_CNAME", "")
    if not (CNAME.match(lab) and CNAME.match(aws)) or lab == aws:
        raise RuntimeError("LAB_CNAME and AWS_CNAME must be two different <id>.cfargotunnel.com names.")
    return {"lab": lab, "aws": aws}


def decide(event):
    """Return (target, drill, reason), or (None, False, why) when the event asks for nothing."""
    if event.get("action") == "switch":
        to = event.get("to")
        if to not in ("lab", "aws"):
            return None, False, "invalid target"
        return to, bool(event.get("drill")), "direct invoke"
    try:
        msg = json.loads(event["Records"][0]["Sns"]["Message"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None, False, "not an alarm message"
    if msg.get("AlarmName") != _env("ALARM_NAME"):
        return None, False, "another alarm"
    state = msg.get("NewStateValue")
    if state == "ALARM":
        return "aws", False, "lab-dark ALARM"
    if state == "OK":
        return "lab", False, "lab-dark OK"
    return None, False, f"state {state} ignored"


def handler(event, _ctx=None, store=None, now=time.time, probe=http_status, cf=cf_call):
    store = store or AwsStore()
    target, drill, reason = decide(event)
    if target is None:
        log(decision="ignored", reason=reason)
        return {"decision": "ignored", "reason": reason}

    sides = _sides()
    name = _env("RECORD_NAME")
    secret = json.loads(store.secret(_env("PARAM_CF")))
    token, zone = secret["api_token"], secret["zone_id"]

    q = f"/zones/{zone}/dns_records?type=CNAME&name={name}"
    found = cf("GET", q, token).get("result", [])
    if len(found) != 1:
        raise RuntimeError(f"Expected one CNAME named {name}, found {len(found)}. Nothing was changed.")
    rec = found[0]
    current = next((s for s, c in sides.items() if c == rec["content"]), None)
    if current is None:
        log(decision="refused", reason="record matches neither side", to=target)
        raise RuntimeError("The record points at neither the Lab nor the AWS tunnel. Nothing was changed.")
    if current == target:
        log(decision="noop", side=current, reason=reason)
        return {"decision": "noop", "side": current}

    last = store.get(STATE_ID) or {}
    t = int(now())
    if not drill and t - int(last.get("at", 0)) < int(_env("MIN_DWELL_S", "600")):
        log(decision="held", side=current, to=target, reason="dwell", since=int(last.get("at", 0)))
        return {"decision": "held", "side": current}

    if target == "aws":
        code = probe(_env("AWS_PROBE_URL"))
        if code not in UP_CODES:
            log(decision="refused", side=current, to="aws", reason="aws side not answering", probe=code)
            return {"decision": "refused", "side": current, "probe": code}

    cf("PATCH", f"/zones/{zone}/dns_records/{rec['id']}", token, {"content": sides[target]})
    back = cf("GET", f"/zones/{zone}/dns_records/{rec['id']}", token).get("result", {})
    if back.get("content") != sides[target]:
        log(decision="failed", side=current, to=target, reason="read-back differs")
        raise RuntimeError("The record read back differently from what was written.")
    store.put(STATE_ID, side=target, at=t, reason=reason, drill=drill)
    log(decision="switched", side=target, was=current, reason=reason, drill=drill, verified=True)
    return {"decision": "switched", "side": target, "was": current, "drill": drill}
