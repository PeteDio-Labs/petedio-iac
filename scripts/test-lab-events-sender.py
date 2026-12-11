#!/usr/bin/env python3
"""Test roles/lab-watchdog's events sender against a fake Loki and a fake /events endpoint.

Each failure mode here would pass a deploy and still ship nothing:

- a post that fails must exit non-zero and keep the cursor, or events are dropped for good;
- a 200 that wrote fewer events than it received must count as a failure;
- a second run after a clean one must ship nothing, or every run repeats the whole window;
- every batch must stay inside the endpoint's caps (50 events, 16 KiB);
- an empty Loki window must say "0 events read", never a silent pass.

Run:  python3 scripts/test-lab-events-sender.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SENDER = os.path.join(ROOT, "ansible", "roles", "lab-watchdog", "files", "lab-events-sender.py")
failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + detail))
    if not ok:
        failures.append(name)


class Fake:
    rows = []          # (ts_ns, line) Loki holds
    posts = []         # each batch the endpoint received
    mode = "ok"        # ok | fail | short | forbidden


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        start, end, limit = int(q["start"][0]), int(q["end"][0]), int(q["limit"][0])
        vals = [[str(t), l] for t, l in sorted(Fake.rows) if start <= t < end][:limit]
        body = json.dumps({"status": "success", "data": {"result": [{"stream": {}, "values": vals}] if vals else []}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers["Content-Length"])
        raw = self.rfile.read(n)
        if Fake.mode == "forbidden" or self.headers.get("x-heartbeat-secret") != "S3CRET":
            self.send_response(403)
            self.end_headers()
            return
        if Fake.mode == "fail":
            self.send_response(500)
            self.end_headers()
            return
        evs = json.loads(raw)
        Fake.posts.append((evs, len(raw)))
        written = len(evs) - 1 if Fake.mode == "short" else len(evs)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"written": written, "received": len(evs)}).encode())


srv = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_port
tmp = tempfile.mkdtemp()
hb = os.path.join(tmp, "heartbeat")
open(hb, "w").write('url = "%s/"\nheader = "x-heartbeat-secret: S3CRET"\n' % base)
cur = os.path.join(tmp, "cursor")
env = dict(os.environ, EVENTS_LOKI=base, EVENTS_HEARTBEAT=hb, EVENTS_CURSOR=cur, EVENTS_LOOKBACK_S="3000000000")


def run(*args):
    p = subprocess.run([sys.executable, SENDER, *args], env=env, capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def line(i, kind="alert.firing"):
    return json.dumps({"event_id": "e%d" % i, "kind": kind, "rule": "host-down", "key": "host=h%d" % i, "host": "h%d" % i, "source": "metric-alerts"})


# 1. An empty window says so and exits 0.
Fake.rows, Fake.posts, Fake.mode = [], [], "ok"
rc, out, err = run()
check("empty window: exit 0 and says 0 events read", rc == 0 and "0 events read" in out, out + err)

# 2. 120 events ship in batches inside the caps, and the cursor moves to the last one.
Fake.rows = [(1_000 + i, line(i)) for i in range(120)]
rc, out, err = run()
check("120 events: exit 0", rc == 0, out + err)
check("120 events: all written", sum(len(b) for b, _ in Fake.posts) == 120, out)
check("every batch within 50 events and 15000 bytes", all(len(b) <= 50 and n <= 15000 for b, n in Fake.posts), str([(len(b), n) for b, n in Fake.posts]))
check("cursor holds the last timestamp", open(cur).read() == str(1_119), open(cur).read())
ev = Fake.posts[0][0][0]
check("event maps id, ts, source, level, msg", set(ev) == {"id", "ts", "source", "level", "msg"} and ev["level"] == "error" and ev["id"] == "e0", str(ev))

# 3. A second run ships nothing.
Fake.posts = []
rc, out, err = run()
check("rerun ships nothing", rc == 0 and not Fake.posts and "0 events read" in out, out + err)

# 4. A failed post exits non-zero and keeps the cursor.
Fake.rows += [(5_000, line(900, "alert.resolved"))]
Fake.mode = "fail"
rc, out, err = run()
check("failed post: exit non-zero", rc != 0, out + err)
check("failed post: cursor kept", open(cur).read() == str(1_119))
check("failed post: stderr says FAILED with counts", "FAILED" in err and "events read" in err, err)

# 5. A short write counts as a failure.
Fake.mode = "short"
rc, out, err = run()
check("short write: exit non-zero", rc != 0, out + err)
check("short write: cursor kept", open(cur).read() == str(1_119))

# 6. A wrong secret is refused and not hidden.
Fake.mode = "forbidden"
rc, out, err = run()
check("forbidden: exit non-zero", rc != 0, out + err)

# 7. Recovery ships the held event once, as info.
Fake.mode, Fake.posts = "ok", []
rc, out, err = run()
check("recovery ships the held event", rc == 0 and len(Fake.posts) == 1 and Fake.posts[0][0][0]["level"] == "info", out + err)

# 8. --check posts nothing and keeps the cursor.
Fake.rows += [(9_000, line(901))]
Fake.posts = []
rc, out, err = run("--check")
check("--check posts nothing", rc == 0 and not Fake.posts and "check:" in out, out + err)
check("--check keeps the cursor", open(cur).read() == str(5_000), open(cur).read())

# 8a. A field longer than the endpoint keeps is cut, so one long line cannot hold the cursor.
Fake.rows += [(9_100, json.dumps({"event_id": "big", "kind": "alert.firing", "key": "k" * 40000}))]
Fake.posts = []
rc, out, err = run()
sent = [e for b, _ in Fake.posts for e in b]
check("long field: ships, cut to 200 characters", rc == 0 and len(sent) == 2 and all(len(v) <= 200 for e in sent for v in e.values()), out + err)
check("long field: cursor moved past it", open(cur).read() == str(9_100), open(cur).read())

# 8b. A line newer than the settle window waits, and the cursor does not pass it.
import time
fresh = int(time.time() * 1e9)
Fake.rows += [(fresh, line(950))]
Fake.posts = []
rc, out, err = run()
check("settle window: a fresh line is not read yet", rc == 0 and not Fake.posts and "0 events read" in out, out + err)
check("settle window: cursor kept", open(cur).read() == str(9_100), open(cur).read())
Fake.rows = [r for r in Fake.rows if r[0] != fresh]

# 8c. A full page that ends inside a run of one timestamp ships the whole run, each line once.
Fake.rows += [(20_000 + i, line(2000 + i)) for i in range(499)] + [(30_000, line(3000 + j)) for j in range(3)]
Fake.posts = []
rc, out, err = run()
ids = [e["id"] for b, _ in Fake.posts for e in b]
check("same-timestamp run across a page: all 502 shipped once", rc == 0 and len(ids) == 502 and len(set(ids)) == 502, out + err + " %d ids" % len(ids))
check("same-timestamp run: cursor at the run", open(cur).read() == str(30_000), open(cur).read())

# 9. A heartbeat file with no secret refuses to run.
open(hb, "w").write('url = "%s/"\n' % base)
rc, out, err = run()
check("no secret: exits non-zero", rc != 0 and "FAILED" in (out + err), out + err)

print("\n%d failure(s)" % len(failures))
sys.exit(1 if failures else 0)
