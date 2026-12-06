"""Failover switch for auth.pdlab.dev (PET-936).

Moves one Cloudflare DNS record between the Lab tunnel and the AWS tunnel. It runs in AWS, not on
the Lab runner, because a Lab outage takes the runner down too.

LEVEL-TRIGGERED. A scheduled tick reads the Lab heartbeat that handler.py stores and decides from
what is true now, so a refused or failed attempt is retried on the next tick. An edge-triggered
alarm message would be lost.

- The Lab is dark when TWO signals agree on two ticks in a row: the heartbeat is older than
  HEARTBEAT_MAX_AGE, and Authentik's own health URL does not answer through Cloudflare. The
  heartbeat alone says only that 247 cannot reach AWS, not that Authentik on 119 is down.
- A dark Lab moves the record to AWS, but only when the AWS host proves itself healthy and its
  restored copy is younger than MAX_COPY_AGE_S. The proof is the host's own status file in S3.
  A probe of an Access-gated name proves nothing: Access answers at the edge. A copy that is too
  old is refused, because it would serve accounts and passwords as they were at copy time.
- FAILBACK IS MANUAL. A Lab heartbeat does not show that Authentik on LXC 119 serves, and data
  written on AWS does not copy back. The record returns to the Lab only on a direct invoke with
  {"action": "switch", "to": "lab", "confirm_lab": true}, which says a person checked. That call
  also sets a hold (FAILBACK_HOLD_S): while the heartbeat stays dark, the tick does not move the
  record back to AWS. A live heartbeat or the end of the hold clears it.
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


def cf_call(method, path, token, body=None, timeout=15):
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
    try:
        copy_at = datetime.strptime(st["restored_stamp"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False, "restored_stamp is not a copy time"
    copy_age = now - copy_at
    if copy_age > int(_env("MAX_COPY_AGE_S", "172800")):
        return False, f"the restored copy is {int(copy_age // 3600)} h old"
    return True, "status fresh, server healthy, copy recent"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - stop at the first answer
        return None


def auth_alive(url, timeout=10):
    """True when Authentik's health URL answers 2xx through Cloudflare. A tunnel or origin fault
    shows as a 5xx from Cloudflare, or no answer."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "petedio-failover/1"}), timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001 - any failure to answer is "not alive"
        return False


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
    store.put(STATE_ID, side=target, at=int(now), reason=reason, drill=drill, dark_ticks=int(prev.get("dark_ticks", 0)),
              hold_until=int(prev.get("hold_until", 0)))
    log(decision="switched", side=target, was=was, reason=reason, drill=drill, verified=True)
    return {"decision": "switched", "side": target, "was": was, "drill": drill}


def handler(event, _ctx=None, store=None, now=time.time, cf=cf_call, health=None, alive=None):
    store = store or AwsStore()
    health = health or (lambda t: aws_host_health(store, t))
    alive = alive or (lambda: auth_alive(_env("AUTH_PROBE_URL")))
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
        out = _switch(rec, store, to, "direct invoke", t, bool(event.get("drill")))
        if to == "lab":
            cur = store.get(STATE_ID) or {}
            store.put(STATE_ID, **{**{k: v for k, v in cur.items() if k != "id"}, "hold_until": int(t) + int(_env("FAILBACK_HOLD_S", "21600"))})
            log(decision="hold-set", hold_s=int(_env("FAILBACK_HOLD_S", "21600")))
        return out

    if event.get("source") != "aws.events" and event.get("action") != "tick":
        log(decision="ignored", reason="not a tick or a switch")
        return {"decision": "ignored", "reason": "not a tick or a switch"}

    # Level-triggered tick.
    beat = store.get(HEARTBEAT_ID)
    if not beat:
        log(decision="ignored", reason="no heartbeat item yet")
        return {"decision": "ignored", "reason": "no heartbeat item yet"}
    age = t - int(beat["ts"])
    beat_dark = age > int(_env("HEARTBEAT_MAX_AGE", "900"))
    state = store.get(STATE_ID) or {}

    def save(ticks, hold):
        store.put(STATE_ID, side=state.get("side", "lab"), at=int(state.get("at", 0)), reason=state.get("reason", ""),
                  drill=bool(state.get("drill", False)), dark_ticks=ticks, hold_until=hold)

    hold = int(state.get("hold_until", 0))
    rec = Record(store, cf)
    if not beat_dark:
        save(0, 0)  # a live heartbeat clears the hold and the count
        emf({"FailoverStuck": 0, "FailbackNeeded": 1 if rec.side == "aws" else 0})
        log(decision="lab-alive", side=rec.side, heartbeat_age_s=int(age), failback="manual" if rec.side == "aws" else "none")
        return {"decision": "lab-alive", "side": rec.side}
    if rec.side == "aws":
        save(0, hold)
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="noop", side="aws", reason="lab dark, already on aws")
        return {"decision": "noop", "side": "aws"}
    if hold > int(t):
        save(0, hold)
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="held", reason="a manual failback holds the record on the Lab", hold_left_s=hold - int(t))
        return {"decision": "held"}
    if alive():
        save(0, 0)
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="authentik-alive", reason="heartbeat dark but Authentik answers", heartbeat_age_s=int(age))
        return {"decision": "authentik-alive"}
    ticks = int(state.get("dark_ticks", 0)) + 1
    save(ticks, 0)
    if ticks < 2:
        emf({"FailoverStuck": 0, "FailbackNeeded": 0})
        log(decision="waiting", reason="both signals dark once", dark_ticks=ticks)
        return {"decision": "waiting", "dark_ticks": ticks}
    ok, detail = health(t)
    if not ok:
        emf({"FailoverStuck": 1, "FailbackNeeded": 0})
        log(decision="stuck", reason=f"lab dark, aws host not ok: {detail}", dark_ticks=ticks)
        return {"decision": "stuck", "reason": detail}
    out = _switch(rec, store, "aws", "lab dark on two ticks, both signals", t)
    emf({"FailoverStuck": 0, "FailbackNeeded": 0})
    return out
