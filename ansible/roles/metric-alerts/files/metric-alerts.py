#!/usr/bin/env python3
"""metric-alerts: evaluate PromQL rules against the metrics store and post state changes to the
Lab-Agent DM. Managed by Ansible: roles/metric-alerts (PET-708).

Each rule is a PromQL query that returns a series for every offender and nothing when all is well,
for example `node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.08`. A series that
appears in `for_runs` runs in a row posts FIRING once. A series that disappears after a post
clears silently, as a Loki event only (Pedro, 2026-12-11: reach him only when something needs him). Each state marker follows its own post's result, so a failed post retries on
the next run and a post that never arrived cannot read as sent.

A store that answers nothing is not a quiet lab. The script checks each query's HTTP status, and a
rule named `coverage` counts the live node targets, so an empty store pages instead of reading as
"0 offenders". A failed query or post exits non-zero, so the unit shows it.

  metric-alerts            evaluate, post on a state change
  metric-alerts --check    evaluate and print, post nothing, change no state
  metric-alerts --test     post one test line to prove the bot token and the DM
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

PROM = os.environ.get("METRIC_ALERTS_PROM", "http://127.0.0.1:9090")
RULES = os.environ.get("METRIC_ALERTS_RULES", "/etc/metric-alerts/rules.json")
STATE = os.environ.get("METRIC_ALERTS_STATE", "/var/lib/metric-alerts/state.json")
DISCORD_CURL = os.environ.get("METRIC_ALERTS_DISCORD", "/etc/metric-alerts/discord.curl")
HOST = os.uname().nodename
# Every alert is also an event on one Loki stream (job=events). The event ID is a hash of the
# rule, the offender and the incident start, so a retry or a copy on the other side carries the same
# ID and Loki drops the repeat (PET alert-router, streams design).
LOKI = os.environ.get("METRIC_ALERTS_LOKI", "http://127.0.0.1:3100")
ENV = os.environ.get("METRIC_ALERTS_ENV", "lab")
# A series whose host label matches this is a Lab Villains decoy: it becomes an event and never a DM.
DECOY = re.compile(os.environ.get("METRIC_ALERTS_DECOY_HOST", r"^decoy-"))


def loki_query(expr):
    """Return the instant-vector result for a LogQL metric query (rules with source: loki, PET-958).
    Loki answers in the same vector shape as Prometheus, so the evaluator treats both alike."""
    url = "%s/loki/api/v1/query?%s" % (LOKI, urllib.parse.urlencode({"query": expr}))
    with urllib.request.urlopen(url, timeout=30) as resp:
        body = json.load(resp)
    if body.get("status") != "success" or body["data"].get("resultType") != "vector":
        raise RuntimeError("Loki query failed: %s" % str(body)[:300])
    return body["data"]["result"]


def query(expr):
    """Return the instant-vector result for expr, or raise when the store did not answer."""
    url = "%s/api/v1/query?%s" % (PROM, urllib.parse.urlencode({"query": expr}))
    with urllib.request.urlopen(url, timeout=15) as resp:
        body = json.load(resp)
    if body.get("status") != "success":
        raise RuntimeError("query failed: %s" % body)
    return body["data"]["result"]


HUB_CURL = os.environ.get("METRIC_ALERTS_HUB", "/etc/metric-alerts/hub.curl")


def post(text, severity="page"):
    """Send one message. With a hub config present it goes to the Discord hub, which decides whether
    Pedro is needed and records the event under an ID (pete-bot POST /v1/post). Without one it goes
    straight to Discord, as before, so a host that has no hub token behaves as it always did."""
    if os.path.exists(HUB_CURL):
        body = json.dumps({"from": "metric-alerts@" + HOST, "message": text[:1800], "severity": severity})
        # -f makes an HTTP error a non-zero exit, so a refused token or a down hub fails the post
        # and the marker is not written.
        cmd = ["curl", "-sS", "-f", "-m", "10", "-o", "/dev/null", "-K", HUB_CURL,
               "-H", "Content-Type: application/json", "-d", body]
        return subprocess.run(cmd, check=False).returncode == 0
    cmd = ["curl", "-sS", "-f", "-m", "10", "-o", "/dev/null", "-K", DISCORD_CURL,
           "-H", "Content-Type: application/json", "-d", json.dumps({"content": text})]
    return subprocess.run(cmd, check=False).returncode == 0


# PET digest (design option B): a rule is a page, a digest line or log-only. A page is its own DM now.
# Digest lines from one run go out as one DM. The quiet window holds digest lines (the backup window
# seals Vault around 02:45 ET). A series that resolved less than FLAP_HOLD ago does not notify again.
QUIET = os.environ.get("METRIC_ALERTS_QUIET", "02:30-03:45")
QUIET_TZ = os.environ.get("METRIC_ALERTS_QUIET_TZ", "America/New_York")
# The pve03 backup job stops guests from 02:40 to 03:40 ET, so a rule marked backup_hold (host-down,
# coverage) cannot page inside that window. The run after the window pages if the host is still down.
BACKUP = os.environ.get("METRIC_ALERTS_BACKUP", "02:40-03:40")
FLAP_HOLD = int(os.environ.get("METRIC_ALERTS_FLAP_HOLD", str(6 * 3600)))


def in_window(ts, window):
    """True when ts falls inside window ("HH:MM-HH:MM" in QUIET_TZ). An empty window is off."""
    if not window:
        return False
    from datetime import datetime
    from zoneinfo import ZoneInfo
    start, end = [int(h) * 60 + int(mm) for h, mm in (x.split(":") for x in window.split("-"))]
    t = datetime.fromtimestamp(ts, ZoneInfo(QUIET_TZ))
    return start <= t.hour * 60 + t.minute < end


def in_quiet(ts):
    return in_window(ts, QUIET)


def in_backup(ts):
    return in_window(ts, BACKUP)


def event_id(key, since):
    """One ID per incident: the same rule, offender and start always give the same ID."""
    return hashlib.sha256(("%s@%d" % (key, since)).encode()).hexdigest()[:16]


def push_event(kind, rule, key, metric, since, ts):
    """Append one JSON event to Loki. The line and its timestamp repeat exactly on a retry."""
    line = json.dumps({"event_id": event_id(key, since), "kind": kind, "rule": rule["name"],
                       "key": key, "host": metric.get("host", ""), "since": since, "env": ENV,
                       "source": "metric-alerts"}, sort_keys=True)
    labels = {"job": "events", "kind": kind, "source": "metric-alerts", "env": ENV}
    body = {"streams": [{"stream": labels, "values": [[str(int(ts * 1e9)), line]]}]}
    req = urllib.request.Request(LOKI + "/loki/api/v1/push", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception:  # noqa: BLE001 - a failed push retries on the next run
        return False


def is_decoy(metric):
    return bool(DECOY.search(metric.get("host", "")))


def label_key(rule, metric):
    labels = ",".join("%s=%s" % (k, metric[k]) for k in sorted(metric) if k not in ("__name__", "job", "instance"))
    return "%s{%s}" % (rule, labels)


def describe(rule, series):
    labels = ", ".join("%s=%s" % (k, v) for k, v in sorted(series["metric"].items())
                       if k not in ("__name__", "job", "instance"))
    return "%s (%s) value %s" % (rule["summary"], labels or "no labels", series["value"][1][:8])


def digest_post(text):
    return post(text, "digest")


def evaluate(rules, state, query_fn=query, post_fn=post, mode="run", event_fn=push_event, now=time.time, quiet_fn=in_quiet, digest_fn=None, backup_fn=in_backup, loki_fn=loki_query):
    """Run every rule once. Returns (exit_code, lines_printed)."""
    rc, lines = 0, []
    new_state = {}
    failed = 0
    prom_failed = 0
    prom_rules = sum(1 for r in rules if r.get("source") != "loki")
    outbox = []  # (severity, text, revert): flushed after the rules, so one run is one digest DM
    quiet = quiet_fn(now())
    backup = backup_fn(now())
    backup_held = []
    old_holds = {k: v for k, v in state.get("holds{}", {}).items() if now() - v < FLAP_HOLD}
    holds = dict(old_holds)

    def notify(sev, text, revert, rule=None):
        """True: queued. None: held back this run, the next run tries again. A queued message that
        later fails to post calls revert, so its marker is not left set for a post that never arrived."""
        if sev != "page" and quiet:
            return None
        if backup and rule and rule.get("backup_hold"):
            backup_held.append(rule["name"])
            return None
        outbox.append((sev, text, revert))
        return True

    for rule in rules:
        try:
            result = (loki_fn if rule.get("source") == "loki" else query_fn)(rule["expr"])
        except Exception as err:  # noqa: BLE001 - any failure to read the store is a failed run
            lines.append("rule %s: QUERY FAILED: %s" % (rule["name"], err))
            rc = 1
            failed += 1
            prom_failed += rule.get("source") != "loki"
            # Keep this rule's counters as they were: a failed read proves nothing either way.
            for key, val in state.items():
                if key.startswith(rule["name"] + "{"):
                    new_state[key] = val
            continue
        seen = set()
        for series in result:
            key = label_key(rule["name"], series["metric"])
            seen.add(key)
            prev = state.get(key, {"runs": 0, "posted": False})
            runs, posted = prev["runs"] + 1, prev["posted"]
            since = prev.get("since") or int(now())
            logged = prev.get("logged", False)
            held = False
            decoy = is_decoy(series["metric"])
            lines.append("rule %s: %s FIRING run %d%s" % (rule["name"], key, runs, " (decoy)" if decoy else ""))
            if mode == "run" and runs >= rule.get("for_runs", 1):
                if not logged:
                    if event_fn("alert.firing", rule, key, series["metric"], since, since):
                        logged = True
                    else:
                        rc = 1
                # A decoy never pages: the event is the record, and the scorecard reads it.
                if not posted:
                    sev = rule.get("severity", "digest")
                    if decoy or sev == "log":
                        posted = True
                    elif rule.get("flap_hold", True) and now() - old_holds.get(key, 0) < FLAP_HOLD:
                        posted = True
                        held = True
                        lines.append("rule %s: %s held, it resolved less than %d hours ago" % (rule["name"], key, FLAP_HOLD // 3600))
                    else:
                        res = notify(sev, "FIRING: %s." % describe(rule, series),
                                     lambda k=key: new_state[k].update(posted=False), rule)
                        posted = res is True
            new_state[key] = {"runs": runs, "posted": posted, "since": since, "logged": logged,
                              "decoy": decoy, "host": series["metric"].get("host", ""),
                              "held": held or prev.get("held", False)}
        for key, prev in state.items():
            if not key.startswith(rule["name"] + "{") or key in seen:
                continue
            if mode != "run":
                new_state[key] = prev
                continue
            # The resolve time is fixed on the first run that sees the series gone, so a retry repeats it.
            resolved_at = prev.get("resolved_at") or int(now())
            metric = {"host": prev.get("host", "")}
            ok = True
            if prev.get("logged") and not event_fn("alert.resolved", rule, key, metric, prev.get("since", 0), resolved_at):
                ok = False
            # A series that clears posts nothing: the alert.resolved event is the record, and the
            # 6-hour flap hold below still applies. Pedro is reached only for a firing alert.
            if prev["posted"] and not prev.get("decoy"):
                holds[key] = resolved_at
            if not ok:
                rc = 1
                new_state[key] = dict(prev, resolved_at=resolved_at)  # the marker stays and the next run retries
        lines.append("rule %s: examined, %d firing" % (rule["name"], len(result)))
    # Every PromQL query failing means the store is down, and a down store cannot fire its own rules.
    prev = state.get("store{}", {"runs": 0, "posted": False})
    if prom_rules and prom_failed == prom_rules:
        runs, posted = prev["runs"] + 1, prev["posted"]
        if mode == "run" and runs >= 2 and not posted and backup:
            backup_held.append("store")  # the backup job may have stopped this host: the next run decides
        elif mode == "run" and runs >= 2 and not posted:
            posted = True
            outbox.append(("page", "FIRING: the metrics store at %s answers no query." % PROM,
                           lambda: new_state.__setitem__("store{}", {"runs": runs, "posted": False})))
        new_state["store{}"] = {"runs": runs, "posted": posted}
    elif prev["posted"] and mode == "run":
        lines.append("the metrics store answers again")  # silent: a recovery needs no DM
    elif mode != "run" and "store{}" in state:
        new_state["store{}"] = prev
    if mode == "run":
        digest = [(t, rv) for sev, t, rv in outbox if sev != "page"]
        for sev, text, revert in [o for o in outbox if o[0] == "page"]:
            if not post_fn("%s From %s." % (text, HOST)):
                revert()
                rc = 1
        if digest:
            body = "Lab digest from %s, %d change%s (read %d rules):\n%s" % (
                HOST, len(digest), "" if len(digest) == 1 else "s", len(rules), "\n".join("- " + t for t, _ in digest))
            if not (digest_fn or post_fn)(body):
                for _, revert in digest:
                    revert()
                rc = 1
        lines.append("sent %d page, %d digest line%s%s" % (
            len([o for o in outbox if o[0] == "page"]), len(digest), "" if len(digest) == 1 else "s",
            " (quiet window: digest held)" if quiet else ""))
        if backup_held:
            lines.append("backup window: %d page%s held (%s)" % (
                len(backup_held), "" if len(backup_held) == 1 else "s", ", ".join(sorted(set(backup_held)))))
        if holds:
            new_state["holds{}"] = holds
    return rc, lines, new_state


def main(argv):
    mode = "run"
    if argv[1:] == ["--check"]:
        mode = "check"
    elif argv[1:] == ["--test"]:
        ok = post("metric-alerts test from %s. If you can read this, the bot token and the DM work." % HOST)
        print("posted" if ok else "post failed")
        return 0 if ok else 1
    elif argv[1:]:
        print("usage: metric-alerts [--check|--test]", file=sys.stderr)
        return 2
    rules = json.load(open(RULES))
    try:
        state = json.load(open(STATE))
    except (OSError, ValueError):
        state = {}
    rc, lines, new_state = evaluate(rules, state, mode=mode, digest_fn=digest_post)
    print("\n".join(lines))
    print("examined %d rules" % len(rules))
    if mode == "run":
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(new_state, fh)
        os.replace(tmp, STATE)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
