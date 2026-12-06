"""Failover switch for auth.pdlab.dev (PET-936).

Moves one Cloudflare DNS record between the Lab tunnel and the AWS tunnel. It runs in AWS, not on
the Lab runner, because a Lab outage takes the runner down too.

LEVEL-TRIGGERED. A scheduled tick reads the Lab heartbeat that handler.py stores and decides from
what is true now, so a refused or failed attempt is retried on the next tick. An edge-triggered
alarm message would be lost.

- The Lab is dark when the heartbeat is older than HEARTBEAT_MAX_AGE on two ticks in a row.
- A dark Lab moves the record to AWS, but only when the AWS host proves itself healthy. The proof
  is the host's own status file in S3 (phase ok, server healthy, fresh). A probe of the public
  name proves nothing: Cloudflare Access answers an anonymous request at the edge.
- FAILBACK IS MANUAL. A Lab heartbeat does not show that Authentik on LXC 119 serves, and data
  written on AWS does not copy back. The record returns to the Lab only on a direct invoke with
  {"action": "switch", "to": "lab", "confirm_lab": true}, which says a person checked.
- A dark Lab that could not be switched emits FailoverStuck, and a record on AWS with a live Lab
  emits FailbackNeeded. failover.tf alarms on both, so the email topic hears it.

Safety rules, each tested in scripts/test-failover-switch.py: it edits one CNAME by exact name,
refuses a record that matches neither side, reads the record back after the write, and logs one
`failover_event` JSON line per decision without the token.

Standard library plus boto3, which the Lambda runtime provides.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

CF_API = "https://api.cloudflare.com/client/v4"
STATE_ID = "failover-authentik"
HEARTBEAT_ID = "heartbeat"  # written by handler.py
METRIC_NAMESPACE = "PeteDio/Failover"
CNAME = re.compile(r"^[a-z0-9-]+\.cfargotunnel\.com$")


def _env(name, default=None):
    return os.environ.get(name, default)


class AwsStore:
    """DynamoDB for state, SSM for the Cloudflare secret, S3 for the AWS host's status."""

    def __init__(self):
        import boto3

        self._table = boto3.resource("dynamodb").Table(_env("TABLE"))
        self._ssm = boto3.client("ssm")
        self._s3 = boto3.client("s3")

    def get(self, key):
        return self._table.get_item(Key={"id": key}).get("Item")

    def put(self, key, **fields):
        self._table.put_item(Item={"id": key, **fields})

    def secret(self, name):
        return self._ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]

    def status_object(self):
        body = self._s3.get_object(Bucket=_env("STATUS_BUCKET"), Key=_env("STATUS_KEY"))["Body"].read()
        return json.loads(body)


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


def emf(metrics):
    print(json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000),
                 "CloudWatchMetrics": [{"Namespace": METRIC_NAMESPACE, "Dimensions": [[]],
                                        "Metrics": [{"Name": n, "Unit": "Count"} for n in metrics]}]},
        **metrics}))


def aws_host_health(store, now):
    """(ok, detail) from the AWS host's own status file. Anything missing or stale is not ok."""
    try:
        st = store.status_object()
        checked = datetime.strptime(st["checked_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception as e:  # noqa: BLE001 - report the class, never a message
        return False, f"status unreadable ({type(e).__name__})"
    age = now - checked
    if age > int(_env("STATUS_MAX_AGE_S", "600")):
        return False, f"status is {int(age)} s old"
    if st.get("phase") != "ok" or st.get("server_health") != "healthy" or not st.get("restored_stamp"):
        return False, f"phase {st.get('phase')}, server {st.get('server_health')}"
    return True, "status fresh, server healthy"


def _sides():
    lab, aws = _env("LAB_CNAME", ""), _env("AWS_CNAME", "")
    if not (CNAME.match(lab) and CNAME.match(aws)) or lab == aws:
        raise RuntimeError("LAB_CNAME and AWS_CNAME must be two different <id>.cfargotunnel.com names.")
    return {"lab": lab, "aws": aws}


class Record:
    """The one CNAME, read from Cloudflare each time."""

    def __init__(self, store, cf):
        secret = json.loads(store.secret(_env("PARAM_CF")))
        self.token, self.zone, self.cf = secret["api_token"], secret["zone_id"], cf
        name = _env("RECORD_NAME")
        found = cf("GET", f"/zones/{self.zone}/dns_records?type=CNAME&name={name}", self.token).get("result", [])
        if len(found) != 1:
            raise RuntimeError(f"Expected one CNAME named {name}, found {len(found)}. Nothing was changed.")
        self.id, self.content = found[0]["id"], found[0]["content"]
        self.sides = _sides()
        self.side = next((s for s, c in self.sides.items() if c == self.content), None)
        if self.side is None:
            log(decision="refused", reason="record matches neither side")
            raise RuntimeError("The record points at neither the Lab nor the AWS tunnel. Nothing was changed.")

    def move(self, target):
        self.cf("PATCH", f"/zones/{self.zone}/dns_records/{self.id}", self.token, {"content": self.sides[target]})
        back = self.cf("GET", f"/zones/{self.zone}/dns_records/{self.id}", self.token).get("result", {})
        if back.get("content") != self.sides[target]:
            log(decision="failed", to=target, reason="read-back differs")
            raise RuntimeError("The record read back differently from what was written.")


def _switch(rec, store, target, reason, now, drill=False):
    was = rec.side
    rec.move(target)
    prev = store.get(STATE_ID) or {}
    store.put(STATE_ID, side=target, at=int(now), reason=reason, drill=drill, dark_ticks=int(prev.get("dark_ticks", 0)))
    log(decision="switched", side=target, was=was, reason=reason, drill=drill, verified=True)
    return {"decision": "switched", "side": target, "was": was, "drill": drill}


def handler(event, _ctx=None, store=None, now=time.time, cf=cf_call, health=None):
    store = store or AwsStore()
    health = health or (lambda t: aws_host_health(store, t))
    t = now()

    if event.get("action") == "switch":
        to = event.get("to")
        if to not in ("lab", "aws"):
            log(decision="ignored", reason="invalid target")
            return {"decision": "ignored", "reason": "invalid target"}
        if to == "lab" and event.get("confirm_lab") is not True:
            log(decision="refused", to="lab", reason="confirm_lab missing")
            return {"decision": "refused", "reason": "A switch to the Lab needs confirm_lab true: check Authentik on 119 first."}
        rec = Record(store, cf)
        if rec.side == to:
            log(decision="noop", side=to, reason="direct invoke")
            return {"decision": "noop", "side": to}
        if to == "aws":
            ok, detail = health(t)
            if not ok:
                log(decision="refused", to="aws", reason=f"aws host: {detail}")
                return {"decision": "refused", "reason": f"aws host: {detail}"}
        return _switch(rec, store, to, "direct invoke", t, bool(event.get("drill")))

    if event.get("source") != "aws.events" and event.get("action") != "tick":
        log(decision="ignored", reason="not a tick or a switch")
        return {"decision": "ignored", "reason": "not a tick or a switch"}

    # Level-triggered tick.
    beat = store.get(HEARTBEAT_ID)
    if not beat:
        log(decision="ignored", reason="no heartbeat item yet")
        return {"decision": "ignored", "reason": "no heartbeat item yet"}
    age = t - int(beat["ts"])
    dark = age > int(_env("HEARTBEAT_MAX_AGE", "900"))
    state = store.get(STATE_ID) or {}
    ticks = int(state.get("dark_ticks", 0)) + 1 if dark else 0
    store.put(STATE_ID, side=state.get("side", "lab"), at=int(state.get("at", 0)), reason=state.get("reason", ""),
              drill=bool(state.get("drill", False)), dark_ticks=ticks)

    rec = Record(store, cf)
    if not dark:
        emf({"FailoverStuck": 0, "FailbackNeeded": 1 if rec.side == "aws" else 0})
        log(decision="lab-alive", side=rec.side, heartbeat_age_s=int(age), failback="manual" if rec.side == "aws" else "none")
        return {"decision": "lab-alive", "side": rec.side}
    if rec.side == "aws":
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="noop", side="aws", reason="lab dark, already on aws", dark_ticks=ticks)
        return {"decision": "noop", "side": "aws"}
    if ticks < 2:
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="waiting", reason="dark once", dark_ticks=ticks)
        return {"decision": "waiting", "dark_ticks": ticks}
    ok, detail = health(t)
    if not ok:
        emf({"FailoverStuck": 1, "FailbackNeeded": 0})
        log(decision="stuck", reason=f"lab dark, aws host not ok: {detail}", dark_ticks=ticks)
        return {"decision": "stuck", "reason": detail}
    out = _switch(rec, store, "aws", "lab dark on two ticks", t)
    emf({"FailoverStuck": 0, "FailbackNeeded": 0})
    return out
