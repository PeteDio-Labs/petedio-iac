#!/usr/bin/env python3
"""lab-events-sender: ship the lab's event lines from Loki to the off-site watchdog's POST /events.

Managed by Ansible: roles/lab-watchdog. It runs on claude-247, which already holds the heartbeat
URL and secret in /etc/lab-watchdog/heartbeat, so no credential reaches the metrics host and a dead
metrics host cannot silence it.

Each run reads a cursor (the last shipped timestamp in nanoseconds), queries Loki's {job="events"}
stream after it, maps each line to {id, ts, source, level, msg}, and posts batches the endpoint
accepts (at most 50 events and 16 KiB). The cursor moves only after the endpoint answered 200 and
said it wrote every event, so a failed post retries on the next run and the unit exits non-zero.
An event repeated by a retry carries the same id.

The last line says what was examined: events read, batches sent, events written and the cursor. An
empty window prints "0 events read" and never reads as a pass of something it did not check.

  lab-events-sender            ship new events
  lab-events-sender --check    read and print what would ship, post nothing, keep the cursor
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LOKI = os.environ.get("EVENTS_LOKI", "http://192.168.50.240:3100")
HEARTBEAT = os.environ.get("EVENTS_HEARTBEAT", "/etc/lab-watchdog/heartbeat")
CURSOR = os.environ.get("EVENTS_CURSOR", "/var/lib/lab-watchdog/events.cursor")
LOOKBACK_S = int(os.environ.get("EVENTS_LOOKBACK_S", "3600"))
# A writer can push a line a few seconds after the line's own timestamp. The query stops this far
# behind the clock, so the cursor never passes a line that has yet to arrive.
SETTLE_S = int(os.environ.get("EVENTS_SETTLE_S", "30"))
FIELD_MAX = 200     # the endpoint keeps 200 characters of each field
PAGE = 500          # events per Loki query
MAX_PAGES = 20      # a run ships at most 10,000 events, the rest waits for the next run
MAX_COUNT = 50      # the endpoint's cap
MAX_BYTES = 15000   # under the endpoint's 16,384-byte cap


def endpoint():
    """The Function URL and secret from the curl config the heartbeat already uses."""
    url = secret = ""
    for raw in open(HEARTBEAT):
        line = raw.strip()
        if line.startswith("url"):
            url = line.split("=", 1)[1].strip().strip('"')
        elif line.lower().startswith("header") and "x-heartbeat-secret" in line.lower():
            secret = line.split(":", 1)[1].strip().strip('"')
    if not url or not secret:
        raise SystemExit("FAILED: %s holds no url or no x-heartbeat-secret, so nothing was shipped" % HEARTBEAT)
    return url.rstrip("/") + "/events", secret


def to_event(ts_ns, line):
    try:
        d = json.loads(line)
    except ValueError:
        d = {"kind": "raw", "key": line[:100]}
    kind = str(d.get("kind", "event"))
    level = "error" if kind.endswith(".firing") else "info"
    when = datetime.datetime.fromtimestamp(int(ts_ns) / 1e9, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    msg = " ".join(str(x) for x in (kind, d.get("rule", ""), d.get("key", ""), d.get("host", "")) if x)
    # Cut each field to what the endpoint keeps. An uncut field could pass the endpoint's body cap,
    # and a batch it refuses would hold the cursor in place on every later run.
    return {"id": str(d.get("event_id") or ts_ns)[:FIELD_MAX], "ts": when, "source": str(d.get("source", "loki"))[:FIELD_MAX],
            "level": level, "msg": msg[:FIELD_MAX]}


def read_cursor():
    try:
        return int(open(CURSOR).read().strip())
    except (OSError, ValueError):
        return int((time.time() - LOOKBACK_S) * 1e9)


def query(start_ns):
    end_ns = int((time.time() - SETTLE_S) * 1e9)
    if end_ns <= start_ns:
        return []
    qs = urllib.parse.urlencode({"query": '{job="events"}', "start": str(start_ns), "end": str(end_ns),
                                 "limit": str(PAGE), "direction": "forward"})
    with urllib.request.urlopen(LOKI + "/loki/api/v1/query_range?" + qs, timeout=15) as r:
        body = json.load(r)
    if body.get("status") != "success":
        raise RuntimeError("Loki status %s" % body.get("status"))
    rows = [(int(ts), line) for s in body["data"]["result"] for ts, line in s["values"]]
    return sorted(rows)


def batches(events):
    cur, size = [], 2
    for ts_ns, ev in events:
        n = len(json.dumps(ev)) + 1
        if cur and (len(cur) >= MAX_COUNT or size + n > MAX_BYTES):
            yield cur
            cur, size = [], 2
        cur.append((ts_ns, ev))
        size += n
    if cur:
        yield cur


def post(url, secret, evs):
    req = urllib.request.Request(url, data=json.dumps(evs).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-heartbeat-secret": secret})
    with urllib.request.urlopen(req, timeout=15) as r:
        if r.status != 200:
            raise RuntimeError("endpoint answered %s" % r.status)
        out = json.load(r)
    if out.get("written") != len(evs):
        raise RuntimeError("endpoint wrote %s of %d" % (out.get("written"), len(evs)))
    return out["written"]


def main(argv):
    check = "--check" in argv
    url, secret = endpoint()
    cursor = read_cursor()
    read = sent = written = 0
    try:
        for _ in range(MAX_PAGES):
            rows = query(cursor + 1)
            if not rows:
                break
            full = len(rows) >= PAGE
            # A full page can end inside a run of lines that share one timestamp. Leave that run for
            # the next page, because the cursor moves past a timestamp as a whole.
            if full and rows[0][0] < rows[-1][0]:
                rows = [r for r in rows if r[0] < rows[-1][0]]
            read += len(rows)
            for group in batches([(ts, to_event(ts, line)) for ts, line in rows]):
                if check:
                    for _, ev in group:
                        print(json.dumps(ev, sort_keys=True))
                else:
                    written += post(url, secret, [ev for _, ev in group])
                    sent += 1
                    cursor = group[-1][0]
                    os.makedirs(os.path.dirname(CURSOR), exist_ok=True)
                    open(CURSOR, "w").write(str(cursor))
            if check or not full:
                break
            cursor = rows[-1][0]
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as e:
        print("lab-events-sender: FAILED after %d events read, %d batches sent, %d written, cursor %d: %s"
              % (read, sent, written, cursor, str(e)[:200]), file=sys.stderr)
        return 1
    print("lab-events-sender: %d events read, %d batches sent, %d events written, cursor %d%s"
          % (read, sent, written, cursor, " (check: nothing posted, cursor kept)" if check else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
