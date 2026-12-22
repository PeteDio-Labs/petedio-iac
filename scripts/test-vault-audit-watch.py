#!/usr/bin/env python3
"""Test roles/vault-audit-watch's script without a Loki, a Vault or a Discord.

The failures this guards against are silent ones: a window that was not read and looks clean, a
privileged write that no row covers and no finding names, a finding lost because its delivery
failed, and a stopped shipper that reads as a quiet Vault. The audit lines below have the shape
Vault 2.0.1 writes.

Run:  python3 scripts/test-vault-audit-watch.py
"""
import importlib.util
import json
import time
import os
import sys

import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ROLE = os.path.join(ROOT, "ansible", "roles", "vault-audit-watch")
spec = importlib.util.spec_from_file_location("watch", os.path.join(ROLE, "files", "vault-audit-watch.py"))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
with open(os.path.join(ROLE, "defaults", "main.yml"), encoding="utf-8") as fh:
    D = yaml.safe_load(fh)

RULES = {"query": D["vault_audit_watch_query"], "privileged_paths": D["vault_audit_watch_privileged_paths"],
         "allowed": D["vault_audit_watch_allowed"], "known_addresses": ["192.168.50.250", "192.168.50.232"],
         "silence_seconds": 3600, "read_failures_before_page": 3}
failures = []
ran = 0


def check(name, ok, detail=""):
    global ran
    ran += 1
    if not ok:
        failures.append(name)
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, (": " + str(detail)) if detail and not ok else ""))


N = [0]


def line(op, path, role="", policies=("default",), addr="192.168.50.250", error=None, kind="response", prefix="vault-audit: ",
         name="", meta=None, anonymous=False):
    N[0] += 1
    auth = {"display_name": name or ("jwt-github-someone" if role else "token"), "policies": list(policies),
            "token_policies": list(policies), "client_token": "hmac-sha256:abc", "accessor": "hmac-sha256:def"}
    if role:
        auth["metadata"] = {"role": role}
    if meta:
        auth["metadata"] = meta
    if anonymous:
        auth = {"policy_results": {"allowed": True}}
    e = {"type": kind, "time": "2026-12-11T16:00:00.1Z", "auth": auth,
         "request": {"id": "req-%d" % N[0], "operation": op, "path": path, "remote_address": addr}}
    if error:
        e["error"] = error
    return prefix + json.dumps(e)


def reader(lines):
    def read(query, start_ns, end_ns):
        for i, text in enumerate(lines):
            yield start_ns + i, text
    return read


def go(lines, state=None, mode="page", now=1_800_000_000.0, read=None, post_ok=True, event_ok=True, commit=True):
    posts, events = [], []

    def post(text):
        posts.append(text)
        return post_ok

    def event(findings, ts):
        events.extend(findings)
        return event_ok
    code, summary, findings, new = w.run(RULES, dict(state or {}), now, mode, read=read or reader(lines),
                                         post_fn=post, event_fn=event, commit=commit)
    return code, summary, findings, new, posts, events


apply = "vault-config-apply"
routine = [line("update", "sys/policies/acl/deploy-metrics", apply), line("update", "auth/jwt-github/role/deploy-metrics", apply),
           line("read", "kv" + "/data/services/x", "deploy-metrics"), line("update", "auth/token/create/claude-ops", "claude-ops-reissue"),
           line("update", "auth/jwt-github/login", ""), line("read", "sys/policies/acl/breakglass", apply)]
code, summary, findings, new, posts, events = go(routine)
check("routine traffic raises nothing and posts nothing", code == 0 and not findings and not posts, findings)
check("the summary says what was read", "read 6 lines" in summary and "3 privileged writes" in summary, summary)
check("the cursor stops LAG seconds behind now after a clean run", new["cursor_ns"] == int((1_800_000_000.0 - w.LAG) * 1e9))

for name, text in (
    ("the apply role writing a policy outside its names", line("update", "sys/policies/acl/breakglass", apply)),
    ("the apply role writing a token role", line("update", "auth/token/roles/claude-ops", apply)),
    ("a deploy role minting a token", line("update", "auth/token/create", "deploy-metrics")),
    ("a role-less token writing a policy", line("update", "sys/policies/acl/deploy-x", "", ("default", "claude-ops"))),
    ("the re-issue role minting on another token role", line("update", "auth/token/create/other", "claude-ops-reissue")),
    ("anyone disabling an audit device", line("delete", "sys/audit/syslog", apply)),
    ("anyone enabling an auth mount", line("update", "sys/auth/userpass", apply)),
):
    code, _, findings, _, posts, events = go([text])
    check(name + " is a privileged-write finding", code == 1 and [f["rule"] for f in findings] == ["privileged-write"]
          and len(posts) == 1 and len(events) == 1, findings)

code, _, findings, _, posts, _ = go([line("update", "sys/policies/acl/a", "", ("root",)), line("read", "kv/data/x", "", ("root",)),
                                    line("update", "auth/token/create", "", ("root",))])
check("a root session is one finding with a count, not one per path",
      [(f["rule"], f["count"]) for f in findings] == [("root-token", 3)], findings)
code, _, findings, _, _, _ = go([line("read", "kv/data/x", "deploy-metrics", addr="192.168.50.99")])
check("a request from an unlisted address is a finding", [f["rule"] for f in findings] == ["unknown-address"], findings)
code, _, findings, _, _, _ = go([line("update", "sys/policies/acl/breakglass", apply, error="permission denied")])
check("a refused write is not a finding", code == 0 and not findings, findings)
code, summary, findings, _, _, _ = go([line("update", "sys/policies/acl/x", apply).replace('"path"', '"api_key":<redacted>,"path"'), '{broken,"type":"response"}'])
check("a line the shipper broke is an unparsed finding, and a privileged write in it is still reported with no trusted caller",
      sorted((f["rule"], f.get("caller")) for f in findings) == [("privileged-write", "unreadable-line"), ("unparsed", None)]
      and "2 of those unparsed" in summary, findings)
code, _, findings, _, _, _ = go([line("read", "sys/policies/acl/x", apply).replace('"path"', '"api_key":<redacted>,"path"'),
                                 line("update", "kv" + "/data/x", apply).replace('"path"', '"api_key":<redacted>,"path"')])
check("a broken read or a broken ordinary write is only counted as unparsed", [f["rule"] for f in findings] == ["unparsed"], findings)
code, _, findings, _, _, _ = go([line("update", "sys/generate-root/attempt", anonymous=True), line("update", "sys/rekey/init", anonymous=True)])
check("an unauthenticated root generation or rekey is a finding",
      [(f["rule"], f["caller"]) for f in findings] == [("privileged-write", "unauthenticated")] * 2, findings)
code, _, findings, _, _, _ = go([line("update", "sys/policies/acl/a", "", ("root",), error="permission denied"),
                                 line("read", "kv/data/x", "deploy-metrics", addr="192.168.50.99", error="permission denied")])
check("a refused request still reports a root token and an unlisted address",
      sorted(f["rule"] for f in findings) == ["root-token", "unknown-address"], findings)
code, _, findings, _, _, _ = go([line("update", "sys/policies/acl/deploy-x", name="token", meta={"role": apply}),
                                 line("update", "sys/policies/acl/deploy-x", name="token-jwt-github-x", meta={"role": apply}),
                                 line("update", "sys/policies/acl/deploy-x", name="approle", meta={"role": apply})])
check("a role name in token metadata does not borrow that role's rows",
      [(f["rule"], f["count"]) for f in findings] == [("privileged-write", 3)] and not findings[0]["caller"].startswith("role:"), findings)
code, _, findings, _, _, _ = go([line("update", "sys/policies/acl/deploy-x", name="approle", meta={"role_name": apply})])
check("an AppRole login is named by role_name", code == 0 and not findings, findings)
for path in ("sys/storage/raft/snapshot-force", "auth/userpass/users/pedro", "sys/seal", "sys/leases/revoke-force/auth"):
    code, _, findings, _, _, _ = go([line("update", path, apply)])
    check("a write to %s is privileged" % path, [f["rule"] for f in findings] == ["privileged-write"], findings)
dup = line("update", "sys/policies/acl/breakglass", apply)
fake = dup.replace("breakglass", "deploy-fine")
code, _, findings, _, _, _ = go([fake, dup])
check("a fake line that reuses a request id does not hide the real one",
      [f["path"] for f in findings] == ["sys/policies/acl/breakglass"], findings)

# Late lines and the overlap.
T0 = 1_800_000_000.0
first = [(int((T0 - 300) * 1e9), line("update", "sys/policies/acl/breakglass", apply))]
late = (int((T0 - 400) * 1e9), line("update", "auth/token/roles/claude-ops", apply))


def at(rows):
    def read(query, start_ns, end_ns):
        for ts, text in rows:
            if start_ns <= ts < end_ns:
                yield ts, text
    return read


c1 = go([], read=at(first), now=T0)
check("the first run reports the write it read", [f["path"] for f in c1[2]] == ["sys/policies/acl/breakglass"])
c2 = go([], read=at(first + [late]), now=T0 + 120, state=c1[3])
check("a line that arrives late, stamped before the cursor, is still judged",
      [f["path"] for f in c2[2]] == ["auth/token/roles/claude-ops"], c2[2])
c3 = go([], read=at(first + [late]), now=T0 + 240, state=c2[3])
check("the overlap raises nothing twice", c3[0] == 0 and not c3[2], c3[2])
check("the seen set forgets lines older than the overlap",
      not go([], read=at(first + [late]), now=T0 + 9000, state=c3[3])[3]["seen"])

# Modes and delivery.
code, _, findings, new, posts, events = go([line("update", "sys/audit/x", apply)], mode="observe")
check("observe mode records the event and sends no DM", len(findings) == 1 and not posts and len(events) == 1)
code, summary, _, new, posts, _ = go([line("update", "sys/audit/x", apply)], state={"cursor_ns": 5}, post_ok=False)
check("a failed DM keeps the cursor so the window is read again", new.get("cursor_ns") == 5 and "FAILED" in summary, new)
code, _, _, new, _, _ = go([line("update", "sys/audit/x", apply)], state={"cursor_ns": 5}, mode="observe", event_ok=False)
check("a failed Loki event keeps the cursor too", new.get("cursor_ns") == 5, new)
code, _, findings, new, posts, events = go([line("update", "sys/audit/x", apply)], state={"cursor_ns": 5}, commit=False)
check("--check reports and changes nothing", len(findings) == 1 and not posts and not events and new == {"cursor_ns": 5})


# An unread window.
def broken(query, start_ns, end_ns):
    raise RuntimeError("connection refused")
    yield  # pragma: no cover


code, summary, findings, new, posts, _ = go([], read=broken, state={"cursor_ns": 5})
check("an unreadable Loki exits 2 and says nothing was examined", code == 2 and "Nothing was examined" in summary and new["cursor_ns"] == 5)
check("the first unreadable runs do not page", not posts)
code, _, _, new, posts, _ = go([], read=broken, state={"cursor_ns": 5, "read_failures": 2})
check("the third unreadable run pages once", len(posts) == 1 and new["read_failures"] == 3)
code, _, _, new, posts, _ = go([], read=broken, state=new)
check("the fourth does not page again", not posts)


def flood(query, start_ns, end_ns):
    if start_ns < int(1.7e18):  # the look-back before the cursor is quiet
        return
    yield start_ns + 7, line("update", "sys/audit/x", apply)
    raise OverflowError("more than 50000 lines in one window")


code, _, findings, new, posts, _ = go([], read=flood, state={"cursor_ns": int(1.7e18)})
check("a window too large to read is a finding, and what was read is still judged",
      sorted(f["rule"] for f in findings) == ["overflow", "privileged-write"] and len(posts) == 1, findings)
check("after an overflow the cursor stops at the last line read, not at now",
      new["cursor_ns"] == int(1.7e18) + 7, new["cursor_ns"])

# A flood inside the overlap must not pin the watch: each run has to get further than the last.
BASE = int((T0 - 3000) * 1e9)
FLOOD = [(BASE + i * 1000, "junk-%d" % i) for i in range(5000)] + [(BASE + 5000 * 1000 + 5, line("update", "sys/audit/hidden", apply))]


def capped(limit):
    def read(query, start_ns, end_ns):
        n = 0
        for ts, text in FLOOD:
            if start_ns <= ts < end_ns:
                n += 1
                if n > limit:
                    raise OverflowError("more than %d lines in one window" % limit)
                yield ts, text
    return read


st, found_hidden, cursors = {"cursor_ns": BASE}, False, []
for i in range(6):
    c = go([], read=capped(2000), now=T0 + i * 120, state=st)
    st = c[3]
    cursors.append(st["cursor_ns"])
    found_hidden = found_hidden or any(f.get("path") == "sys/audit/hidden" for f in c[2])
check("a flood larger than one run's limit is worked through, and the write behind it is found",
      found_hidden and cursors == sorted(cursors) and cursors[1] > cursors[0] and cursors[-1] == int((T0 + 5 * 120 - w.LAG) * 1e9), cursors)
blind = [f for i in range(3) for f in go([], read=capped(2000), now=T0 + 720 + i * 120, state=st)[2]]
lb = lambda said: [f for f in go([], read=capped(2000), now=T0 + 720, state=dict(st, overlap_blind=said))[2] if "look-back" in f["path"]]  # noqa: E731
check("a look-back too large to re-read is said when it starts, not every run, and again after an hour",
      len(lb(False)) == 1 and not lb(T0 + 600) and len(lb(T0 + 720 - 3601)) == 1, blind)


def crowd(query, start_ns, end_ns):
    if start_ns < int(1.7e18):  # the look-back before the cursor is quiet
        return
    yield start_ns + 1, line("update", "sys/audit/x", apply)
    raise w.Crowd(start_ns + 9)


code, _, findings, new, posts, _ = go([], read=crowd, state={"cursor_ns": int(1.7e18)})
check("a page of one timestamp is reported as unchecked, and the cursor steps past it",
      sorted(f["rule"] for f in findings) == ["overflow", "privileged-write"]
      and any("NOT checked" in f["path"] for f in findings) and new["cursor_ns"] == int(1.7e18) + 10, findings)
code, _, findings, _, _, _ = go([line("update", "auth/userpass/login/pedro", anonymous=True, addr="192.168.50.99", error="invalid username or password")])
check("a refused login from an unlisted address is a finding", [f["rule"] for f in findings] == ["unknown-address"], findings)
code, _, findings, _, _, _ = go([line("update", "sys/policies/acl/deploy-x", name="jwt-x-someone", meta={"role": apply})])
check("a role under another mount's display name does not borrow the JWT mount's rows",
      [f["rule"] for f in findings] == ["privileged-write"], findings)
code, summary, _, new, _, _ = go([line("update", "sys/audit/x", apply)], post_ok=False)
check("a failed delivery on the first run pins the cursor", new.get("cursor_ns") == int((1_800_000_000.0 - w.LAG - w.FIRST_WINDOW) * 1e9), new)

# Silence.
now = 1_800_000_000.0
code, _, findings, new, posts, _ = go([], state={"cursor_ns": 5, "last_line": now - 600})
check("ten quiet minutes is not a finding", not findings and new["last_line"] == now - 600)
code, _, findings, new, posts, _ = go([], state={"cursor_ns": 5, "last_line": now - 3700})
check("an hour with no audit line is a silence finding", [f["rule"] for f in findings] == ["silence"] and new["silent"] and len(posts) == 1)
code, _, findings, new, posts, _ = go([], state={"cursor_ns": 5, "last_line": now - 3900, "silent": True})
check("silence is reported once, not every run", not findings and not posts and new["silent"])
code, _, findings, new, _, _ = go(routine, state={"cursor_ns": 5, "last_line": now - 3900, "silent": True})
check("a line ends the silence", new["silent"] is False and new["last_line"] == now)

# Paging through Loki, with a fake HTTP opener.
class Resp:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return json.dumps({"status": "success", "data": {"result": [{"values": self.rows}]}}).encode()


calls = []


STORE = [[str(1000 + (i + 1) // 2), "line-%d" % i] for i in range(w.PAGE_SIZE + 3)]  # a timestamp pair straddles the page end


def opener(url, timeout=None):
    import urllib.parse
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    calls.append(int(q["start"][0]))
    return Resp([r for r in STORE if int(q["start"][0]) <= int(r[0]) < int(q["end"][0])][:w.PAGE_SIZE])


rows = list(w.loki_range("{q}", 1, 10**12, opener=opener))
check("the next page starts at the last timestamp, so rows that share it are not dropped",
      len(calls) == 2 and calls[1] == int(STORE[w.PAGE_SIZE - 1][0]) and STORE[w.PAGE_SIZE - 1][0] == STORE[w.PAGE_SIZE][0]
      and {r[1] for r in rows} == {r[1] for r in STORE}, (calls, len(rows)))
calls.clear()
STORE[:] = [["5000", "same-%d" % i] for i in range(w.PAGE_SIZE + 50)]
try:
    list(w.loki_range("{q}", 1, 10**12, opener=opener))
    crowded = None
except w.Crowd as err:
    crowded = err.ts
check("a full page of one timestamp raises, and never steps past in silence", crowded == 5000, crowded)

# The defaults themselves.
check("the default mode is page", D["vault_audit_watch_mode"] == "page")
check("no row allows a root token or a wildcard-only path",
      "root" not in D["vault_audit_watch_allowed"] and all(p.strip("*") for v in D["vault_audit_watch_allowed"].values() for p in v))
REAL = ("vault-audit-watch: read 99999 lines from 00:00:00 to 23:59:59 UTC (99999 not seen before, 99999 of those unparsed); "
        "judged 99999 requests, 99999 privileged writes; 99999 findings; mode page")
for width in (20, 60, 200):
    long = w.dm_text([{"rule": "privileged-write", "caller": "role:x", "op": "update", "path": "sys/policies/acl/%s%d" % ("p" * width, i),
                       "addr": "192.168.50.250", "count": 1} for i in range(80)], REAL)
    check("a long DM with a real summary stays under Discord's limit and says it was cut (paths of %d)" % width,
          len(long) <= 2000 and "(cut;" in long and long.endswith(REAL), len(long))

# A line of the right shape with fields of the wrong type is unparsed, never a crash.
good = json.loads(line("update", "sys/audit/x", apply, prefix=""))
shapes = {"auth is a string": ("auth", "x"), "request is a string": ("request", "x"), "request is a list": ("request", [1])}
nested = {"policies is a string": ("auth", "policies", "root"), "policies holds a number": ("auth", "policies", [1]),
          "token_policies is a dict": ("auth", "token_policies", {"a": 1}), "metadata is a list": ("auth", "metadata", ["x"]),
          "role is a number": ("auth", "metadata", {"role": 5}), "display_name is a number": ("auth", "display_name", 5),
          "path is a number": ("request", "path", 5), "operation is a list": ("request", "operation", ["update"]),
          "remote_address is a dict": ("request", "remote_address", {})}
bad_lines = []
for name, (k, v) in shapes.items():
    bad_lines.append(json.dumps(dict(good, **{k: v})))
for name, (k, k2, v) in nested.items():
    e = json.loads(json.dumps(good)); e[k] = dict(e.get(k) or {}, **{k2: v}); bad_lines.append(json.dumps(e))
check("every wrong-typed line parses to nothing", all(w.parse(b) is None for b in bad_lines), [b for b in bad_lines if w.parse(b) is not None])
code, _, findings, new, _, _ = go(bad_lines + [line("update", "sys/audit/after", apply)])
check("wrong-typed lines are an unparsed finding, the write after them is judged, and the cursor moves",
      code == 1 and sorted(f["rule"] for f in findings) == ["privileged-write", "unparsed"] and new["cursor_ns"] == int((1_800_000_000.0 - w.LAG) * 1e9), findings)

# Delivery and state.
code, _, _, _, _, _ = go([line("update", "sys/audit/x", apply)], state={"cursor_ns": 5}, post_ok=False)
check("a failed delivery is exit code 3, which fails the unit", code == 3, code)
st = {"cursor_ns": 5}
pages = []
for i in range(5):
    def boom(query, start_ns, end_ns):
        raise OSError("down")
        yield
    c = go([], read=boom, state=st, post_ok=(i >= 3))
    st = c[3]; pages.append(len(c[4]))
check("the cannot-read page is retried until one lands, then stops", pages == [0, 0, 1, 1, 0], pages)
code, _, findings, new, _, _ = go([], state={"state_lost": True})
check("an unreadable state file is a finding, once", any("state file" in f["path"] for f in findings) and "state_lost" not in new, findings)

# Hostile lines: Loki takes a push from any host, so no line may stop the watch.
deep = 'x {"type":"response","request":' + "[" * 100000
sur = json.dumps(dict(good, request=dict(good["request"], path="sys/policies/acl/\ud800")))
emoji = [json.dumps(dict(good, request=dict(good["request"], id="e%d" % i, path="sys/policies/acl/" + "\U0001F600" * 150 + str(i))))
         for i in range(12)]
code, _, findings, new, posts, _ = go([deep, sur] + emoji + [line("update", "sys/audit/after", apply)])
check("a deeply nested line, a lone surrogate and emoji paths do not stop the run",
      code == 1 and any(f.get("path") == "sys/audit/after" for f in findings) and any(f["rule"] == "unparsed" for f in findings), findings)
check("every reported field is printable ASCII, so the DM's length is the same however it is counted",
      len(posts) == 1 and posts[0].isascii() and len(posts[0]) <= 2000 and w.text_of(findings[0]).encode("ascii"), posts)
for name, bad_state in (("a text cursor", {"cursor_ns": "abc"}), ("a list for seen", {"cursor_ns": 5, "seen": [1]}),
                        ("a text time in seen", {"cursor_ns": 5, "seen": {"k": "x"}}), ("a list", [1])):
    code, _, findings, new = w.run(RULES, bad_state, 1_800_000_000.0, "observe", read=reader([]),
                                   post_fn=lambda t: True, event_fn=lambda f, t: True)
    check("a state file with %s is a finding and a fresh start, not a crash" % name,
          any("state file" in f["path"] for f in findings) and isinstance(new.get("cursor_ns"), int), findings)
st = {"cursor_ns": 5, "read_failures": 3, "read_paged": True}
st = go([line("update", "sys/audit/x", apply)], state=st, post_ok=False)[3]
check("a failed delivery clears the cannot-read page marker, so a later outage pages again", not st.get("read_paged"), st)

# A burst of findings.
sent = []


class _Ok:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def loki(req, timeout=None):
    sent.append(len(req.data))
    if len(req.data) > 4 * 1024 * 1024:
        raise OSError("413")
    return _Ok()


many = [{"rule": "privileged-write", "caller": "role:" + "c" * 280, "op": "update", "path": "sys/policies/acl/" + "p" * 270 + str(i),
         "addr": "192.168.50.250", "count": 1} for i in range(4500)]
check("4,500 long findings go to Loki in 23 pushes, each far under Loki's 4 MB burst",
      w.push_events(many, 1_800_000_000.0, opener=loki) and len(sent) == 23 and max(sent) < 512 * 1024, (len(sent), max(sent)))
burst = [line("update", "sys/policies/acl/fake-%d" % i, apply) for i in range(2500)]
code, _, findings, new, posts, events = go(burst)
check("a run with more findings than the cap records the cap, counts the rest, and still moves the cursor",
      len(events) == w.MAX_FINDINGS + 1 and "500 more findings" in events[-1]["path"] and code == 1
      and new["cursor_ns"] == int((1_800_000_000.0 - w.LAG) * 1e9) and len(posts[0]) <= 2000, len(events))
code, _, _, _, posts, _ = go([line("update", "sys/audit/x", apply)], state={"cursor_ns": 5}, event_ok=False)
check("when Loki refuses the findings the DM says so", code == 3 and "could NOT be written to Loki" in posts[0], posts)
for name, bad_state in (("an infinite cursor", {"cursor_ns": float("inf")}), ("a cursor past any date", {"cursor_ns": 1e30}),
                        ("a NaN failure count", {"cursor_ns": 5, "read_failures": float("nan")})):
    code, _, findings, new = w.run(RULES, bad_state, 1_800_000_000.0, "observe", read=reader([]),
                                   post_fn=lambda t: True, event_fn=lambda f, t: True)
    check("a state file with %s is a finding and a fresh start" % name, any("state file" in f["path"] for f in findings), findings)

# Size: a fake line cannot make a finding large enough for Loki to refuse the push.
fat = [json.dumps(dict(good, auth=dict(good["auth"], display_name="token", metadata={}, policies=["p%d-%s" % (n, "x" * 280) for n in range(800)]),
                       request=dict(good["request"], id="fat%d" % i, path="sys/policies/acl/fat%d" % i))) for i in range(20)]
sent.clear()
code, _, findings, new, _, _ = w.run(RULES, {}, 1_800_000_000.0, "observe", read=reader(fat), post_fn=lambda t: True,
                                     event_fn=lambda f, t: w.push_events(f, t, opener=loki)) + (None, None)
check("20 fake lines of 240 KB each give findings that fit one small push, and the cursor moves",
      len(findings) == 20 and sent and max(sent) < 64 * 1024 and all(len(w.text_of(f)) < 800 for f in findings)
      and new["cursor_ns"] == int((1_800_000_000.0 - w.LAG) * 1e9), (len(findings), sent))
sent.clear()
big = [dict(m, path="sys/policies/acl/" + "q" * 5000 + str(i)) for i, m in enumerate(many[:300])]
check("a push is cut by bytes as well as by count", w.push_events(big, 1.8e9, opener=loki) and max(sent) < 700 * 1024, sent)
code, _, findings, _, _, events = go(burst + ['{broken,"type":"response"}'], state={"state_lost": True})
check("the watch's own notices come before a burst, so the cap cannot cut them",
      any(f["rule"] == "unparsed" for f in events[:5]) and any("state file" in f["path"] for f in events[:5]), [f["rule"] for f in events[:5]])

# Memory: a page of very large lines is asked for again with fewer lines.
BIG = [[str(2000 + i), "L%d " % i + "z" * 2000] for i in range(400)]
asked = []


def big_opener(url, timeout=None):
    import urllib.parse
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    asked.append(int(q["limit"][0]))
    return Resp([r for r in BIG if int(q["start"][0]) <= int(r[0]) < int(q["end"][0])][:int(q["limit"][0])])


keep_max, keep_min = w.BODY_MAX, w.MIN_PAGE
w.BODY_MAX, w.MIN_PAGE = 200 * 1024, 10
rows = list(w.loki_range("{q}", 1, 10**12, opener=big_opener))
check("an answer over the byte limit is asked for again with a smaller page, and every line is still read",
      asked[0] == w.PAGE_SIZE and asked[1] < w.PAGE_SIZE and {r[1] for r in rows} == {r[1] for r in BIG}, asked[:4])
w.BODY_MAX = 1024
try:
    list(w.loki_range("{q}", 1, 10**12, opener=big_opener))
    refused = False
except RuntimeError:
    refused = True
check("a smallest page that is still too large is a read failure, not an empty read", refused)
w.BODY_MAX, w.MIN_PAGE = keep_max, keep_min

# A decoy "path" in a line the shipper broke.
decoy = ('vault-audit: {"time":"t","type":"response","auth":{"display_name":"token","metadata":{"path":"kv' + '/data/x","note":"token=<redacted>},'
         '"policies":["default"]},"request":{"id":"r","operation":"delete","path":"sys/audit/syslog","remote_address":"192.168.50.9"}}')
code, _, findings, _, _, _ = go([decoy])
check("a harmless path planted before the request does not hide the privileged one in a broken line",
      ("privileged-write", "sys/audit/syslog", "unreadable-line") in [(f["rule"], f.get("path"), f.get("caller")) for f in findings], findings)

longp = decoy.replace("sys/audit/syslog", "sys/policies/acl/" + "n" * 400).replace('"note"', '"esc":"a\\\\b","note"')
code, _, findings, _, _, _ = go([longp])
check("a very long privileged path in a broken line is still judged on its first characters",
      [f["rule"] for f in findings if f["rule"] == "privileged-write"] == ["privileged-write"], findings)

# The last-good-run metric.
import tempfile
tmp = tempfile.mkdtemp()
w.OUT, w.STATE, w.RULES = os.path.join(tmp, "m.prom"), os.path.join(tmp, "state.json"), os.path.join(tmp, "rules.json")
json.dump(dict(RULES, mode="observe"), open(w.RULES, "w"))
keep_run = w.run
one = lambda q, a, b: iter([(a + 1, line("update", "sys/audit/x", apply))])  # noqa: E731
w.run = lambda *a, **k: keep_run(*a, read=one, event_fn=lambda f, t: True, **k)
rc = w.main(["x"])
wrote = os.path.exists(w.OUT) and "vault_audit_watch_last_ok_run_timestamp_seconds 1" in open(w.OUT).read()
check("a run that read its window and delivered its finding exits 0 and writes the last-good-run metric", rc == 0 and wrote, rc)
os.remove(w.OUT)
w.run = lambda *a, **k: keep_run(*a, read=one, event_fn=lambda f, t: False, **k)
os.remove(w.STATE)
rc = w.main(["x"])
check("a run that could not deliver exits 2 and writes no metric", rc == 2 and not os.path.exists(w.OUT), rc)


def down(q, a, b):
    raise OSError("down")
    yield


w.run = lambda *a, **k: keep_run(*a, read=down, event_fn=lambda f, t: True, **k)
rc = w.main(["x"])
check("a run that could not read exits 2 and writes no metric", rc == 2 and not os.path.exists(w.OUT), rc)
w.run = keep_run

# The protected apply: allowed, and still said.
padm = "vault-protected-apply"
RULES_A = dict(RULES, announce=D["vault_audit_watch_announce"])
got = w.evaluate([w.parse(line("update", "sys/policies/acl/terraform", padm)), w.parse(line("update", "auth/jwt-github/role/terraform", padm)),
                  w.parse(line("read", "sys/policies/acl/terraform", padm)), w.parse(line("update", "sys/auth/userpass", padm)),
                  w.parse(line("update", "sys/policies/acl/vault-config-apply", padm, error="permission denied")),
                  w.parse(line("update", "sys/policies/acl/deploy-x", apply))], RULES_A)[0]
check("each privileged write by the protected apply is an admin-apply finding, a write outside its rows is a privileged-write, "
      "and the first gate's writes stay quiet",
      sorted((f["rule"], f["path"]) for f in got) == [("admin-apply", "auth/jwt-github/role/terraform"), ("admin-apply", "sys/policies/acl/terraform"),
                                                     ("privileged-write", "sys/auth/userpass")], got)
got = w.evaluate([w.parse(line("update", "sys/policies/acl/Vault-Config-Apply", padm)), w.parse(line("update", "sys/policies/acl/Deploy-x", apply))], RULES_A)[0]
check("a privileged write to a name in capitals is a finding for every caller, because Vault lands it on the lowercase name",
      [f["rule"] for f in got] == ["privileged-write", "privileged-write"], got)
got = w.evaluate([w.parse(line("update", p, padm)) for p in ("sys/policies/acl/ vault-config-apply", "sys/policies/acl/vault-config-apply ",
                                                             "sys/policies/acl/a%20b", "auth/jwt-github/role/x\ty")], RULES_A)[0]
check("a privileged write to a name with a space or any character outside a plain name is a finding, because Vault trims the name",
      [f["rule"] for f in got] == ["privileged-write"] * 4, got)
# The quiet tier (PET-1027): digest rules and quiet root addresses go to the digest, everything else pages.
def tier(lines, rules):
    pages, digests = [], []
    w.run(rules, {}, 1_800_000_000.0, "page", read=reader(lines), post_fn=lambda t: pages.append(t) or True,
          event_fn=lambda f, t: True, digest_fn=lambda t: digests.append(t) or True)
    return pages, digests


RULES_Q = dict(RULES_A, known_addresses=[], digest_rules=["admin-apply"], quiet_root_addresses=["192.168.50.4"])
root = dict(policies=("root",))
pg, dg = tier([line("update", "sys/policies/acl/terraform", padm)], RULES_Q)
check("an admin-apply goes to the digest and sends no page", not pg and len(dg) == 1, (pg, dg))
pg, dg = tier([line("read", "kv/data/x", addr="192.168.50.4", **root)], RULES_Q)
check("root from a quiet address with no change ID goes to the digest", not pg and len(dg) == 1, (pg, dg))
pg, dg = tier([line("read", "kv/data/x", addr="192.168.50.4", **root)], dict(RULES_Q, quiet_root_addresses=[]))
check("root from 192.168.50.4 pages while the quiet list is empty", len(pg) == 1 and not dg, (pg, dg))
pg, dg = tier([line("read", "kv/data/x", addr="192.168.50.99", **root)], RULES_Q)
check("root from any other address still pages", len(pg) == 1 and not dg, (pg, dg))
pg, dg = tier([line("update", "sys/auth/userpass", padm)], RULES_Q)
check("a privileged write with no row still pages", len(pg) == 1 and not dg, (pg, dg))
pg, dg = tier([line("update", "sys/policies/acl/terraform", padm), line("read", "kv/data/x", addr="192.168.50.99", **root)], RULES_Q)
check("one run with both tiers sends one page and one digest", len(pg) == 1 and len(dg) == 1, (pg, dg))
pg, dg = tier([line("read", "kv/data/x", addr="192.168.50.4", **root)], RULES_A)
check("rules with no quiet tier page as before", len(pg) == 1 and not dg, (pg, dg))
check("the rules file carries the quiet tier", "digest_rules:" in open(os.path.join(ROLE, "tasks", "main.yml")).read())

# Repeat window (PET-1027).
def windowed(batches, rules, state=None):
    pages, digests, st = [], [], dict(state or {})
    for now, lines in batches:
        _, _, _, st = w.run(rules, st, now, "page", read=reader(lines), post_fn=lambda t: pages.append(t) or True,
                            event_fn=lambda f, t: True, digest_fn=lambda t: digests.append(t) or True)[:4]
    return pages, digests, st


RULES_W = dict(RULES_A, known_addresses=[], repeat_rules=["root-token"], repeat_window_seconds=14400)
t0 = 1_800_000_000.0
r4 = lambda a: line("read", "kv/data/x", addr=a, **root)  # noqa: E731
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 1800, [r4("192.168.50.4")])], RULES_W)
check("the same root finding pages once inside the window and goes to the digest the second time", len(pg) == 1 and len(dg) == 1, (pg, dg))
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 1800, [r4("192.168.50.9")])], RULES_W)
check("root from a new address pages at once", len(pg) == 2 and not dg, (pg, dg))
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 15000, [r4("192.168.50.4")])], RULES_W)
check("the same root finding pages again after the window", len(pg) == 2 and not dg, (pg, dg))
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 1800, [line("update", "sys/auth/userpass", padm)])], RULES_W)
check("a different finding type pages inside the window", len(pg) == 2, (pg, dg))
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 1800, [r4("192.168.50.4")])], dict(RULES_W, repeat_window_seconds=0))
check("a zero window pages every time", len(pg) == 2 and not dg, (pg, dg))
many = [line("update", "sys/policies/acl/p%03d-%s" % (i, "x" * 20), addr="192.168.50.4", **root) for i in range(30)]
pg, dg, st = windowed([(t0, many), (t0 + 1800, many + [line("update", "sys/policies/acl/zzz", addr="192.168.50.4", **root)])], RULES_W)
check("a root write added past the 400-character display cut pages inside the window", len(pg) == 2 and not dg, (len(pg), len(dg)))
keys = []
orig_post = w.post
w.post = lambda text, severity="page": True
for now in (t0, t0 + 14400 + 60):
    w.run(RULES_W, {}, now, "page", read=reader([r4("192.168.50.4")]), post_fn=lambda t: keys.append(w.HUB_KEY["key"]) or True,
          event_fn=lambda f, t: True, digest_fn=lambda t: True)
w.post = orig_post
check("a renewed page after the window carries a different hub key from the first", len(keys) == 2 and keys[0] != keys[1], keys)
keys = []
for now in (t0, t0 + 60):
    w.run(RULES_W, {}, now, "page", read=reader([r4("192.168.50.4")]), post_fn=lambda t: keys.append(w.HUB_KEY["key"]) or True,
          event_fn=lambda f, t: True, digest_fn=lambda t: True)
check("a retry inside one window keeps the same hub key", len(keys) == 2 and keys[0] == keys[1], keys)
pg, dg, st = windowed([(t0, [r4("192.168.50.4")]), (t0 + 1800, [line("update", "sys/policies/acl/x", addr="192.168.50.4", **root)])], RULES_W)
check("a root privileged write pages inside the window after a root read from the same address", len(pg) == 2 and not dg, (pg, dg))
pg, dg, st = windowed([(t0, [line("update", "sys/policies/acl/x", addr="192.168.50.4", **root)]),
                       (t0 + 1800, [line("update", "sys/policies/acl/y", addr="192.168.50.4", **root)])], RULES_W)
check("a root privileged write to a different path pages inside the window", len(pg) == 2 and not dg, (pg, dg))
# Repeat window for the findings a cut line makes (CHG-0014).
RULES_U = dict(RULES_W, repeat_rules=["root-token", "unparsed"])
broken = lambda n: [line("update", "auth/token/create", apply).replace('"path"', '"api_key":<redacted>,"path"')] + ['{broken%d,"type":"response"}' % i for i in range(n)]
pg, dg, st = windowed([(t0, broken(1)), (t0 + 3600, broken(3))], RULES_U)
check("unparsed pages once in the window and goes to the digest the second time, while the cut-line write pages both times", len(pg) == 2 and len(dg) == 1 and sum("- unparsed:" in p for p in pg) == 1 and "unreadable-line" in pg[1], (pg, dg))
pg, dg, st = windowed([(t0, broken(1)), (t0 + 3600, broken(30))], RULES_U)
check("ten times as many unparsed lines pages again inside the window", sum("- unparsed:" in p for p in pg) == 2, (pg, dg))
pg, dg, st = windowed([(t0, broken(1)), (t0 + 3600, [line("update", "sys/policies/acl/x", apply)])], RULES_U)
check("a write by a trusted caller still pages inside the window", any("sys/policies/acl/x" in p for p in pg), (pg, dg))
check("an unparsed count in the same order of magnitude does not change the finding's key, ten times as many does", w.finding_key({"rule": "unparsed", "path": "2 audit lines did not parse, so they were not checked"}) == w.finding_key({"rule": "unparsed", "path": "4 audit lines did not parse, so they were not checked"}) != w.finding_key({"rule": "unparsed", "path": "40 audit lines did not parse, so they were not checked"}))
check("a count in any other rule's path still changes its key", w.finding_key({"rule": "x", "path": "a 2"}) != w.finding_key({"rule": "x", "path": "a 4"}))
check("repeats() takes a rule name or a rule:caller entry", w.repeats({"rule": "a", "caller": "b"}, ["a"]) and w.repeats({"rule": "a", "caller": "b"}, ["a:b"]) and not w.repeats({"rule": "a", "caller": "c"}, ["a:b"]) and not w.repeats({"rule": "a"}, ["b"]))
check("the role defaults hold unparsed and not the cut-line write", "  - unparsed\n" in open(os.path.join(ROLE, "defaults", "main.yml")).read() and '  - "privileged-write:unreadable-line"' not in open(os.path.join(ROLE, "defaults", "main.yml")).read())
check("the window state passes the state check", w.sound(st).get("paged") is not None or not st.get("paged"), st)
# A page longer than the hub accepts is refused, the window stays pinned, and the watch stalls (2026-12-22).
burst = [{"rule": "admin-apply", "caller": "role:vault-protected-apply", "op": "update", "path": "auth/jwt-github/role/deploy-some-longish-name-%d" % i, "addr": "192.168.50.250", "count": 2} for i in range(1667)]
note = "vault-audit-watch: read 5841 lines from 17:00:00 to 18:10:00 UTC (100 not seen before, 4 of those unparsed; 1204 cut lines judged from their first part); judged 7196 requests, 806 privileged writes; 1667 findings; mode page"
check("a page for a burst of findings fits the hub's 1800-character limit", all(len(w.dm_text(burst[:n], note + "x" * pad)) <= 1800 for n in (30, 200, 1667) for pad in range(0, 200, 7)))
check("the watch's page limit is the hub's", w.MAX_DM == 1800)
many = [line("update", "auth/jwt-github/role/r%03d" % i, "vault-protected-apply", addr="192.168.50.250") for i in range(40)]
posts = []
_, _, fl, _ = w.run(dict(RULES_A, announce=["role:vault-protected-apply"]), {}, 1_800_000_000.0, "page",
                    read=reader(many + [line("update", "sys/policies/acl/zzz", "deploy-metrics")]),
                    post_fn=lambda x: posts.append(x) or True, event_fn=lambda f, ts: True, digest_fn=lambda x: True)[:4]
check("an unexpected write leads the findings and survives the DM cut behind a burst of receipts", fl[0]["rule"] == "privileged-write" and any("sys/policies/acl/zzz" in p for p in posts), [f["rule"] for f in fl][:3])
check("the rules file carries the repeat window", "repeat_window_seconds:" in open(os.path.join(ROLE, "tasks", "main.yml")).read())
check("the rules file carries the announce list", "announce:" in open(os.path.join(ROLE, "tasks", "main.yml")).read())


# Cut lines. The journal on 223 cuts a line longer than 2000 characters, and Vault 2.0.1 writes
# "type" last, so only the last part holds it.
def long_line(op, path, role="", fill=2600, kind="response", vary=False, **kw):
    e = json.loads(line(op, path, role, prefix="", **kw))
    # vary: no two parts of the line read alike
    e["response"] = {"data": {"filler": "".join("%07d " % i for i in range(fill // 8 + 1))[:fill] if vary else "f" * fill}}
    e.pop("type")
    e["type"] = kind  # last, as Vault writes it
    return json.dumps(e)


def cut(text, n=2000):
    return [text[i:i + n] for i in range(0, len(text), n)]


def stamped(rows, start=1_799_999_000_000_000_000, step=1000):
    def read(query, start_ns, end_ns):
        return iter([(start + i * step, row) for i, row in enumerate(rows) if start_ns <= start + i * step < end_ns])
    return read


def named(findings):
    return [(f["rule"], f.get("caller"), f.get("path")) for f in findings if f["rule"] == "privileged-write"]


def rules_of(findings):
    return sorted(f["rule"] for f in findings)


START = {"cursor_ns": 1_799_998_000_000_000_000}
REAL = [("privileged-write", "role:deploy-metrics", "sys/policies/acl/breakglass")]
big_write = long_line("update", "sys/policies/acl/breakglass", "deploy-metrics")
parts = cut(big_write)
check("the fixture is cut the way the journal cuts it", len(parts) == 2 and len(parts[0]) == 2000 and '"type"' not in parts[0] and w.parse(parts[1]) is None)
check("a first part says who asked and what, on its own", w.view(parts[0])[0] == "view" and w.parse(w.view(parts[0])[1])["path"] == "sys/policies/acl/breakglass")
check("view reads only the start of a cut object", [w.view(t)[0] for t in ('{"auth":{"a":1},"request":{"operation":"read","pa', '{"auth":{"a":1}', '{"a":1}', "x", '{"a" 1,"b":"cccccccccccccc',
                                                                          '{"auth":{},"request":{"operation":"read","path":"p","remote_address":"a","zz":"cut')]
      == ["open", "open", "bad", "bad", "bad", "view"])
check("fit tells a cut line from a broken one", [w.fit(t) for t in ('{"a":"b', '{"a":tru', '{"a":1', '{"a":1}', '{"a":1}}', '{"a" 1,"b":"cccccccccccc', "x")]
      == ["open", "open", "open", "whole", "bad", "bad", "bad"])
code, summary, findings, _, _, _ = go(None, read=stamped(parts), state=START)
check("a privileged write cut in two is judged by its real caller, and its rest is not reported",
      named(findings) == REAL and rules_of(findings) == ["privileged-write"] and "1 cut lines judged from their first part" in summary, (findings, summary))
three = cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", fill=4700))
code, summary, findings, _, _, _ = go(None, read=stamped(three), state=START)
check("a line cut in three is one finding and no part is unparsed", len(three) == 3 and rules_of(findings) == ["privileged-write"] and "0 of those unparsed" in summary, (findings, summary))
ok_read = cut(long_line("read", "kv/data/iac/minio", "deploy-metrics"))
mixed = [line("read", "kv/data/x", "deploy-metrics", kind="request", prefix="")] + ok_read + ["2026-12-11T16:00:00.000Z [INFO]  core: vault is unsealed"] + cut(long_line("read", "kv/data/x", "deploy-metrics", kind="request"))
code, summary, findings, new, _, _ = go(None, read=stamped(mixed), state=START)
check("whole request entries and Vault's own log lines are counted and raise nothing, and cut reads are clean",
      code == 0 and not findings and "2 cut lines judged from their first part, 2 not audit responses); judged 2 requests" in summary, (findings, summary))
code, summary, findings, _, _, _ = go(None, read=stamped([parts[1]]), state=START)
check("a rest with no first part is unparsed", rules_of(findings) == ["unparsed"], findings)
code, summary, findings, _, _, _ = go(None, read=stamped([parts[0], line("read", "kv/data/x", "deploy-metrics", prefix="")]), state=START)
check("a first part with no rest is still judged by its real caller, and the line after it is judged",
      named(findings) == REAL and rules_of(findings) == ["privileged-write"] and "judged 2 requests" in summary, (findings, summary))

# Pushed parts. Loki takes a push from any host, so a row can sit between two real parts.
fake_rest = 'f"}}, "request": {"id": "f", "operation": "read", "path": "kv/data/iac/minio", "remote_address": "192.168.50.250"}, "type": "response"}'
check("the fake rest does join and does parse as a harmless read", w.parse(parts[0] + fake_rest)["op"] == "read")
code, summary, findings, _, _, _ = go(None, read=stamped([parts[0], fake_rest, parts[1]]), state=START)
check("a fake rest pushed between two parts does not change what the first part says, and the real rest is left over as unparsed",
      named(findings) == REAL and "unparsed" in rules_of(findings), (findings, summary))
as_request = 'f"}}, "type": "request"}'
check("the fake rest does turn the joined line into a request entry", w.sort_line(parts[0] + as_request)[0] == "request")
code, summary, findings, _, _, _ = go(None, read=stamped([parts[0], as_request, parts[1]]), state=START)
check("a fake rest that turns a cut response into a request entry does not hide the write or its caller", named(findings) == REAL, (findings, summary))
# Two forgeries (Codex on petedio-iac#896): a rest that says Vault refused the write, then a first
# part that turns the real rest into a read. Both joins parse and neither part is left over.
denied_tail = 'f"}}, "error": "permission denied", "type": "response"}'
read_head = parts[0].replace('"operation": "update"', '"operation": "read"') + "ff"
check("the two forged parts have the shape of real ones",
      len(read_head) == 2000 and w.parse(parts[0] + denied_tail)["error"] and w.parse(read_head + parts[1])["op"] == "read")
code, summary, findings, _, _, _ = go(None, read=stamped([parts[0], denied_tail, read_head, parts[1]]), state=START)
check("a forged refusal and a forged first part together do not hide the write", named(findings) == REAL, (findings, summary))
# A whole real line of exactly the cut length, wrapped by two pushed rows so that a join uses it
# as a middle part (the independent review of eb21d20).
exact = None
for fill in range(1500, 2100):
    t = long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", fill=fill)
    if len(t) == 2000:
        exact = t
        break
wrap_a = '{"pad":"' + "a" * (2000 - 14) + '","k":'
check("the wrapping rows have the shape the attack needs", exact and len(wrap_a) == 2000 and w.fit(wrap_a + exact + "}") == "whole" and w.sort_line(wrap_a + exact + "}")[0] == "other")
code, summary, findings, _, _, _ = go(None, read=stamped([wrap_a, exact, "}"]), state=START)
check("a whole line that a pushed join uses as a middle part is still judged", named(findings) == REAL, (findings, summary))
code, summary, findings, _, _, _ = go(None, read=stamped([exact, line("read", "kv/data/x", "deploy-metrics", prefix="")]), state=START)
check("a whole line of exactly the cut length is judged as it is", named(findings) == REAL and "0 cut lines judged" in summary, (findings, summary))

# Request entries. Vault writes one before each response, and a cut one has the same first part.
N[0] = 5000
pair = cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", kind="request"))
N[0] = 5000  # the same request id in both entries, as Vault writes them
pair += cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics"))
code, summary, findings, _, _, _ = go(None, read=stamped(pair), state=START)
check("a cut request entry and its cut response are judged once", named(findings) == REAL and findings[0]["count"] == 1 and "judged 1 requests" in summary, (findings, summary))
refused = cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", error="permission denied"))
check("the refusal is in the first part of the fixture", '"error"' in refused[0])
code, summary, findings, _, _, _ = go(None, read=stamped(refused), state=START)
check("a refused write that was cut stays no finding", code == 0 and not findings, findings)
N[0] = 5001
both_cut = cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", kind="request"))
N[0] = 5001
both_cut += refused[:0] + cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", error="permission denied"))
code, summary, findings, _, _, _ = go(None, read=stamped(both_cut), state=START)
check("the stated cost: a refused write whose request entry is cut too is reported, because a request entry carries no refusal", named(findings) == REAL, findings)

# A request that does not end in the first part: every later row that completes it is judged.
far = cut(long_line("update", "sys/policies/acl/breakglass", "deploy-metrics", fill=300, meta={"role": "deploy-metrics", "pad": "p" * 2100}))
check("the fixture's request starts in the second part", len(far) == 2 and w.view(far[0])[0] == "open" and '"path"' not in far[0])
code, summary, findings, _, _, _ = go(None, read=stamped(far), state=START)
check("a request that ends in the second part is judged by its real caller", named(findings) == REAL and rules_of(findings) == ["privileged-write"], (findings, summary))
fake_next = 'p"}}, "request": {"id": "g", "operation": "read", "path": "kv/data/iac/minio", "remote_address": "192.168.50.250"}, "zz": "'
check("the pushed next part completes the request as a harmless read", w.view(far[0] + fake_next)[0] == "view" and w.parse(w.view(far[0] + fake_next)[1])["op"] == "read")
code, summary, findings, _, _, _ = go(None, read=stamped([far[0], fake_next, far[1]]), state=START)
check("a pushed next part does not hide it: the real next part is tried too, and the real rest, which the pushed part displaced from the join, is reported as it is",
      sorted(named(findings)) == sorted(REAL + [("privileged-write", "unreadable-line", "sys/policies/acl/breakglass")])
      and [f["path"][:2] for f in findings if f["rule"] == "unparsed"] == ["2 "], (findings, summary))
# A first part that ends inside its path, its real rest lost on the way, and a pushed row that
# finishes the path as something harmless (the independent review of ef02db0).
seal = line("update", "sys/seal", "deploy-metrics", prefix="")
orphan = seal[:seal.index("sys/seal") + len("sys/seal")]
pushed = '-not", "remote_address": "192.168.50.250"}, "type": "response"}'
check("the pushed row does finish the request as a harmless path", w.view(orphan)[0] == "open" and w.parse(orphan + pushed)["path"] == "sys/seal-not")
code, summary, findings, _, _, _ = go(None, read=stamped([orphan, pushed]), state=START)
check("a first part that ends inside a privileged path is reported as it is, whatever row finishes it",
      ("privileged-write", "unreadable-line", "sys/seal") in named(findings) and "unparsed" in rules_of(findings), (findings, summary))
crowd_after = [far[0]] + ["noise %d" % i for i in range(w.MAX_CANDS + 1)] + [far[1]]
code, summary, findings, _, _, _ = go(None, read=stamped(crowd_after), state=START)
check("more rows after such a first part than the watch tries is an overflow finding, never a clean run",
      "overflow" in rules_of(findings) and "unparsed" in rules_of(findings), (findings, summary))

# The joiner itself.
j = w.Joiner(2000)
rows = []
for ts, text in [(10, parts[0]), (10, parts[0]), (11, parts[1]), (11, parts[1])]:
    rows += j.feed(ts, text)
rows += j.flush()
check("a part that paging repeats is fed once: one judged row, one join, nothing left over",
      len(rows) == 1 and rows[0][0] == 10 and rows[0][2] and j.joined == 1 and j.viewed == 1, [(r[0], r[2]) for r in rows])
j = w.Joiner(2000)
rows = j.feed(10, parts[1]) + j.feed(10, parts[0]) + j.flush()
check("a rest that sorts before its first part at one timestamp is still accounted for", len(rows) == 1 and rows[0][2] and j.joined == 1, [(r[0], r[2]) for r in rows])
j = w.Joiner(0)
check("a cut length of 0 turns the joiner off", j.feed(10, parts[0]) + j.feed(11, parts[1]) == [(10, parts[0], False), (11, parts[1], False)])
eight = cut(long_line("read", "kv/data/iac/minio", "deploy-metrics", fill=14000, vary=True))
busy = eight + [line("read", "kv/data/iac/minio", "deploy-metrics", prefix="") for _ in range(31)]
code, summary, findings, _, _, _ = go(None, read=stamped(busy), state=START)
check("a real line of eight parts followed by 31 ordinary lines is one clean request", len(eight) == 8 and code == 0 and not findings
      and "0 of those unparsed; 1 cut lines judged" in summary and "judged 32 requests" in summary, (findings, summary))
# A crowd of rows that are each a first part and a fitting rest of every other: only a push makes
# this. The budget ends the work, says so, and the write behind the crowd is still found.
crowd_rows = ['{"%s":' % (("%04d" % i) + "k" * 1992) for i in range(300)]
keep_budget = w.JOIN_BYTES
w.JOIN_BYTES = 2 << 20
code, summary, findings, new, _, _ = go(None, read=stamped(crowd_rows + [line("update", "sys/policies/acl/breakglass", "deploy-metrics", prefix="")], step=10), state=START)
code2, summary2, findings2, _, _, _ = go(None, read=stamped(crowd_rows + parts, step=10), state=START)
check("past the budget a real cut write is still judged by its real caller", "overflow" in rules_of(findings2) and named(findings2) == REAL, (rules_of(findings2), summary2))
j = w.Joiner(2000)
for i, text in enumerate(crowd_rows):
    j.feed(1000 + i, text)
j.flush()
check("the work of one read on cut lines is bounded", j.spent and j.work <= w.JOIN_BYTES + 2000 * (w.MAX_PARTS + 2), j.work)
w.JOIN_BYTES = keep_budget
check("a crowd of fitting parts ends at the budget as an overflow finding, the write after it is judged, and the cursor moves",
      len(crowd_rows[0]) == 2000 and "overflow" in rules_of(findings) and named(findings) == REAL
      and new["cursor_ns"] > START["cursor_ns"], (rules_of(findings), summary))

# A tag before every part. The author has not seen a live cut line, so both shapes must work: the
# tag counted inside the 2000 characters, and the tag put before each part of a cut message.
tagged_three = ["vault-audit: " + x for x in three]
code, summary, findings, _, _, _ = go(None, read=stamped(tagged_three), state=START)
check("parts that each carry a tag before the cut message are judged by the real caller, and no part is unparsed",
      len(tagged_three[0]) == 2013 and named(findings) == REAL and rules_of(findings) == ["privileged-write"] and "1 cut lines judged" in summary, (findings, summary))
inside = cut("vault-audit: " + big_write)
code, summary, findings, _, _, _ = go(None, read=stamped(inside), state=START)
check("a tag counted inside the cut length works too", len(inside[0]) == 2000 and named(findings) == REAL and rules_of(findings) == ["privileged-write"], (findings, summary))
tagged_far = ["vault-audit: " + x for x in far]
code, summary, findings, _, _, _ = go(None, read=stamped(tagged_far), state=START)
check("a request that ends in the second tagged part is judged by its real caller", named(findings) == REAL and rules_of(findings) == ["privileged-write"], (findings, summary))

# Length. The first deploy read no cut line: the parts in Loki were not 2000 characters long.
for size in (1500, 1987, 2048, 3000):
    odd = cut(big_write, size)
    code, summary, findings, _, _, _ = go(None, read=stamped(odd), state=START)
    check("a line cut at %d characters is judged by its real caller and no part is unparsed" % size,
          named(findings) == REAL and rules_of(findings) == ["privileged-write"] and "1 cut lines judged" in summary, (findings, summary))
uneven = [big_write[:1700], big_write[1700:2100], big_write[2100:]]
code, summary, findings, _, _, _ = go(None, read=stamped(uneven), state=START)
check("parts of uneven length are judged and accounted for", named(findings) == REAL and rules_of(findings) == ["privileged-write"], (findings, summary))
broken_whole = line("update", "sys/policies/acl/breakglass", "deploy-metrics", prefix="").replace('"path"', '"api_key":<redacted>,"path"')
check("a whole line the shipper broke in the middle is not taken for a first part", not w.Joiner(2000).first(broken_whole) and w.fit(broken_whole) == "bad")

# A crowd of two-character rows, each a first part (the independent review of ef02db0). The
# budget counts a floor for every parse, so the crowd ends in an overflow finding in seconds.
import time as _time
tiny = ['{"'] * 1 + ['{"%x' % i for i in range(20000)]
t0 = _time.time()
code, summary, findings, new, _, _ = go(None, read=stamped(tiny + parts, step=10), state=START)
took = _time.time() - t0
check("20,000 tiny first parts end at the budget well inside the unit's 110 second limit, and the real cut write after them is judged",
      took < 30 and "overflow" in rules_of(findings) and named(findings) == REAL and new["cursor_ns"] > START["cursor_ns"], (round(took, 1), rules_of(findings)))
j = w.Joiner(2000)
for i, text in enumerate(tiny[:3000]):
    j.feed(1000 + i, text)
j.flush()
check("a short text is charged the floor", j.work >= w.PARSE_FLOOR * 100 and j.work % w.PARSE_FLOOR == 0, j.work)
shared = [0]
a1, a2 = w.Joiner(2000, shared), w.Joiner(2000, shared)
a1.charge("x"); a2.charge("y")
check("the forward read and the look-back share one budget", shared[0] == 2 * w.PARSE_FLOOR)

# Time. Parts are stamped microseconds apart.
late = [(1_799_999_000_000_000_000, parts[0]), (1_799_999_000_000_000_000 + 6_000_000_000, parts[1])]
code, summary, findings, _, _, _ = go(None, read=lambda q, a, b: iter([r for r in late if a <= r[0] < b]), state=START)
check("a part that comes more than a second later is not a rest: the first part is judged and the late part is unparsed",
      named(findings) == REAL and "unparsed" in rules_of(findings), (findings, summary))
# The window ends between the two parts: the cursor waits at the first part and the next run reads both.
edge_now = 1_800_000_000.0
edge_end = int((edge_now - w.LAG) * 1e9)
edge = [(edge_end - 1000, parts[0]), (edge_end + 1000, parts[1])]
edge_read = lambda q, a, b: iter([r for r in edge if a <= r[0] < b])  # noqa: E731
code, summary, findings, st, _, _ = go(None, read=edge_read, state={"cursor_ns": edge_end - 10**9}, now=edge_now)
check("a first part at the very end of the window is held for the next run", not findings and st["cursor_ns"] == edge_end - 1000, (findings, st.get("cursor_ns")))
code, summary, findings, st2, _, _ = go(None, read=edge_read, state=st, now=edge_now + 120)
check("the next run judges it once, and its rest is not reported", named(findings) == REAL and rules_of(findings) == ["privileged-write"], findings)
code, summary, findings, _, _, _ = go(None, read=edge_read, state=st2, now=edge_now + 240)
check("the look-back reads the same parts again and raises nothing twice", code == 0 and not findings, findings)
quiet = ["2026-12-11T16:00:00.000Z [INFO]  core: something"]
now = 1_800_000_000.0
code, _, findings, new, _, _ = go(None, read=stamped(quiet, start=int((now - 300) * 1e9)), state={"cursor_ns": int((now - 400) * 1e9), "last_line": now - 4000, "silent": False}, now=now)
check("Vault's own log lines do not reset the silence clock", rules_of(findings) == ["silence"], findings)
check("the default query has no line filter, and the rules file carries the cut length",
      "|" not in D["vault_audit_watch_query"] and D["vault_audit_watch_split_at"] == 2000 and "split_at:" in open(os.path.join(ROLE, "tasks", "main.yml")).read())

# Hub routing: with a hub config the DM goes to the hub as a page with a key from the findings.
import subprocess as _sp, tempfile as _tf
_calls = []
class _R:  # stands in for subprocess.run
    returncode = 0
_real_run = w.subprocess.run
w.subprocess.run = lambda cmd, check=False: (_calls.append(cmd), _R())[1]
_hub = _tf.NamedTemporaryFile(delete=False); _hub.close()
w.HUB_CURL = _hub.name
w.HUB_KEY["key"] = "vault-audit-watch:abc"
ok = w.post("hello")
body = json.loads(_calls[-1][_calls[-1].index("-d") + 1])
check("with a hub config the DM goes to the hub as a keyed page",
      ok and "-K" in _calls[-1] and _calls[-1][_calls[-1].index("-K") + 1] == _hub.name
      and body["severity"] == "page" and body["key"] == "vault-audit-watch:abc" and body["from"].startswith("vault-audit-watch@")
      and "content" not in body, str(body))
w.HUB_CURL = "/nonexistent/hub.curl"
w.post("hello")
check("without a hub config the DM goes straight to Discord", "content" in json.loads(_calls[-1][_calls[-1].index("-d") + 1]))
w.subprocess.run = _real_run
os.unlink(_hub.name)

# Review: root use from another address is a different key, so the hub's repeat hold cannot hide it.
_f1 = [{"rule": "root-token", "caller": "root", "op": "read", "path": "any path", "addr": "192.168.50.4", "count": 1}]
_f2 = [dict(_f1[0], addr="10.0.0.9")]
import hashlib as _h
def _k(fs): return "\n".join(sorted("%s|%s|%s|%s|%s" % (f.get("rule"), f.get("caller", ""), f.get("op", ""), f.get("path", ""), f.get("addr", "")) for f in fs))
check("the hub key tells apart the same finding from another address", _k(_f1) != _k(_f2) and "10.0.0.9" in _k(_f2))
check("the hub key is built from addr and op in the source", 'f.get("addr", "")' in open(os.path.join(ROLE, "files", "vault-audit-watch.py")).read())


# PET-1060: root that traces to a declared change is recorded with its ID and does not page.
_now = 1_800_000_000.0
_t0 = int(_now - w.LAG - w.FIRST_WINDOW)
def _iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
_decl = {"chg": "CHG-0002", "pet": "PET-1070", "addr": "192.168.50.250", "from": _iso(_t0 - 60), "until": _iso(_t0 + 3600)}
_tag = {"chg": "CHG-0002", "pet": "PET-1070"}
# PET-1098: the change feed says which changes are closed. The run reads it through w.closed_changes;
# these tests stub that, and test the real function below with a fake Loki.
_real_closed = w.closed_changes
_feed = {"closed": {}, "fail": False}
def _fake_closed(read, now):
    if _feed["fail"]:
        raise RuntimeError("loki down")
    return dict(_feed["closed"])
w.closed_changes = _fake_closed
_old = RULES.get("root_changes")
RULES["root_changes"] = [_decl]
code, _, findings, _, posts, events = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("tagged root inside its declared change is recorded, not paged",
      code == 0 and not posts and [f["rule"] for f in findings] == ["root-change"] and len(events) == 1
      and findings[0].get("change_id") == "CHG-0002" and findings[0].get("pet") == "PET-1070", (code, findings, posts))
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250")])
check("raw root with no ID still pages inside the window", code == 1 and len(posts) == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta={"chg": "CHG-0003", "pet": "PET-1070"})])
check("root with another change ID pages", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.232", meta=_tag)])
check("tagged root from another address pages", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
RULES["root_changes"] = [dict(_decl, until=_iso(_t0 - 30), **{"from": _iso(_t0 - 3600)})]
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("tagged root after its window ended pages", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
for name, bad in (("a window over four hours", dict(_decl, until=_iso(_t0 + 5 * 3600))), ("a backwards window", dict(_decl, until=_iso(_t0 - 600))),
                  ("a bad change ID", dict(_decl, chg="CHG-2")), ("a typo in a time", dict(_decl, until="soon")), ("no address", {k: v for k, v in _decl.items() if k != "addr"})):
    RULES["root_changes"] = [bad]
    code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
    check(name + " is ignored, so root pages", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
RULES["root_changes"] = [_decl]
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag),
                                    line("read", "kv" + "/data/y", "", ("root",), addr="192.168.50.250")])
check("a tagged and a raw root request in one run: only the raw one pages",
      code == 1 and len(posts) == 1 and sorted(f["rule"] for f in findings) == ["root-change", "root-token"] and "CHG-0002" not in posts[0], (findings, posts))
code, _, findings, _, posts, _ = go([line("update", "sys/policies/acl/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("a tagged root privileged write is still not a privileged-write page (root has no row)", [f["rule"] for f in findings] == ["root-change"], findings)
if _old is None:
    RULES.pop("root_changes", None)
else:
    RULES["root_changes"] = _old
check("the default declares no root change", D["vault_audit_watch_root_changes"] == [])

# PET-1098: a declared change the feed shows closed, or a feed that cannot be read, does not stand.
RULES["root_changes"] = [_decl]
_feed["closed"] = {"CHG-0002": _t0 - 100}
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("root under a change that closed before the request pages", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
_feed["closed"] = {"CHG-0002": _t0 + 3000}
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("root before the change closed is still recorded, not paged", code == 0 and [f["rule"] for f in findings] == ["root-change"], findings)
_feed["closed"] = {"CHG-0009": _t0 - 100}
code, _, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("another change closing changes nothing", code == 0 and [f["rule"] for f in findings] == ["root-change"], findings)
_feed["closed"], _feed["fail"] = {}, True
code, summary, findings, _, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("an unreadable feed honours no declared change, says so, and root pages",
      code == 1 and [f["rule"] for f in findings] == ["root-token"] and "change feed could not be read" in summary, (findings, summary))
_feed["fail"] = False
code, summary, _, _, _, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("the summary says how many closed changes it knows", "change feed: 0 closed change(s) known" in summary, summary)
RULES["root_changes"] = []
code, summary, _, _, _, _ = go([line("read", "kv" + "/data/x", "", ("default",))])
check("with no declared change the feed is not read and the summary does not mention it", "change feed" not in summary, summary)
_feed["fail"] = True
code, summary, _, _, _, _ = go([line("read", "kv" + "/data/x", "", ("default",))])
check("an unreadable feed does not matter when nothing is declared", code == 0 and "change feed" not in summary, summary)
_feed["fail"] = False
# PET-1098 review: a close the watch learned is kept in state, so Loki forgetting it changes nothing.
RULES["root_changes"] = [_decl]
_feed["closed"] = {"CHG-0002": _t0 - 100}
_, _, _, _st, _, _ = go([line("read", "kv" + "/data/x", "", ("default",))])
check("a learned close is kept in the state", _st.get("closed") == {"CHG-0002": _t0 - 100}, _st.get("closed"))
_feed["closed"] = {}
code, _, findings, _, _, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)], state=_st)
check("root under a change closed earlier still pages after the feed forgets the close", code == 1 and [f["rule"] for f in findings] == ["root-token"], findings)
# PET-1098 review: a request let through before the close arrived is judged again when it does.
_feed["closed"] = {}
code, _, findings, _, _, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
_, _, _, _st1, _, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("a request let through is remembered in the state", len(_st1.get("exempt") or []) == 1 and _st1["exempt"][0]["chg"] == "CHG-0002", _st1.get("exempt"))
_ts = _st1["exempt"][0]["ts"]
_feed["closed"] = {"CHG-0002": _ts - 5}
code, summary, findings, _st2, posts, _ = go([], state=_st1, now=1_800_000_000.0 + 60)
check("the close arriving later makes the earlier request page, once", code == 1 and [f["rule"] for f in findings] == ["root-token"] and len(posts) == 1
      and "now judged after a close" in summary and not _st2.get("exempt"), (findings, summary))
code, _, findings, _, posts, _ = go([], state=_st2, now=1_800_000_000.0 + 120)
check("and it does not page a second time", code == 0 and not findings and not posts, findings)
_feed["closed"] = {"CHG-0002": _ts + 500}
code, _, findings, _st3, _, _ = go([], state=_st1, now=1_800_000_000.0 + 60)
check("a close after the request leaves it let through", code == 0 and not findings and len(_st3.get("exempt") or []) == 1, (findings, _st3.get("exempt")))
_feed["closed"] = {}
_old_exempt = dict(_st1, exempt=[dict(_st1["exempt"][0], ts=_ts - 2 * 86400)])
_feed["closed"] = {"CHG-0002": 0}
code, _, findings, _st4, _, _ = go([], state=_old_exempt, now=1_800_000_000.0 + 60)
check("a request older than a day is dropped, not judged again", not findings and not _st4.get("exempt"), (findings, _st4.get("exempt")))
check("a bad closed or exempt field in the state marks it lost", w.sound({"closed": {"CHG-0002": "x"}}) == {"state_lost": True} and w.sound({"exempt": [1]}) == {"state_lost": True})
# PET-1098 review: the cut on closes never drops one a declared change refers to; exemptions are one per change and address, and overflow fails closed.
_cache = w.keep_closed({"CHG-0002": 10, "CHG-0003": 20, "CHG-0004": 30}, ["CHG-0002"])
w.CLOSED_KEEP = 1
_cut = w.keep_closed({"CHG-0002": 10, "CHG-0003": 20, "CHG-0004": 30}, ["CHG-0002"])
w.CLOSED_KEEP = 500
check("keep_closed keeps a referenced close past the limit and fills the rest by age", _cut == {"CHG-0002": 10} and len(_cache) == 3, (_cut, _cache))
w.CLOSED_KEEP = 2
_cut = w.keep_closed({"CHG-0002": 10, "CHG-0003": 20, "CHG-0004": 30}, ["CHG-0002"])
w.CLOSED_KEEP = 500
check("keep_closed fills up to the limit with the newest others", _cut == {"CHG-0002": 10, "CHG-0004": 30}, _cut)
_feed["closed"] = {}
_, _, _, _stm, _, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag), line("read", "kv" + "/data/y", "", ("root",), addr="192.168.50.250", meta=_tag)])
check("two let-through requests for one change and address are one entry", len(_stm.get("exempt") or []) == 1, _stm.get("exempt"))
w.EXEMPT_MAX = 0
code, summary, findings, _stn, posts, _ = go([line("read", "kv" + "/data/x", "", ("root",), addr="192.168.50.250", meta=_tag)])
w.EXEMPT_MAX = 500
check("more exemptions than the limit page as an overflow", code == 1 and "overflow" in [f["rule"] for f in findings] and len(posts) == 1, (findings, summary))
def _feed_read(lines):
    return lambda q, a, b: iter([(i + 1, l) for i, l in enumerate(lines)])
_good = '{"kind":"change.closed","change_id":"CHG-0002","at":"2026-12-19T01:00:00Z"}'
_later = '{"kind":"change.closed","change_id":"CHG-0002","at":"2026-12-19T09:00:00Z"}'
_junk = ["not json", "{}", '{"kind":"change.closed","change_id":"CHG-2","at":"2026-12-19T01:00:00Z"}', '{"kind":"change.opened","change_id":"CHG-0007","at":"2026-12-19T01:00:00Z"}',
         '{"kind":"change.closed","change_id":"CHG-0008","at":"yesterday"}']
_got = _real_closed(_feed_read([_later, _good] + _junk), 1_800_000_000)
check("the feed parser keeps the earliest close of a change and skips malformed or non-close lines", _got == {"CHG-0002": 1_797_642_000}, _got)
check("the feed parser asks for the closed kind of the change feed only", 'kind="change.closed"' in w.CLOSED_QUERY and 'source="change-feed"' in w.CLOSED_QUERY)
w.closed_changes = _real_closed


# PET-1060 review: a forged tagged twin must not hide a raw root cut line that shares its request ID.
_old = RULES.get("root_changes")
RULES["root_changes"] = [dict(_decl, **{"from": _iso(1_799_998_000), "until": _iso(1_800_000_000)})]
_raw = long_line("read", "kv" + "/data/x", "", policies=("root",), addr="192.168.50.250")
_tagged = long_line("read", "kv" + "/data/x", "", policies=("root",), addr="192.168.50.250", meta=_tag)
_rid = json.loads(_raw[_raw.index("{"):])["request"]["id"]
_tid = json.loads(_tagged[_tagged.index("{"):])["request"]["id"]
_tagged = _tagged.replace(_tid, _rid)
for _name, _order in (("tagged first", [_tagged, _raw]), ("raw first", [_raw, _tagged])):
    _rows = [x for t in _order for x in cut(t)]
    code, summary, findings, _, posts, _ = go(None, read=stamped(_rows), state=START)
    check("twin cut root lines with the same ID but different change tags are both judged (" + _name + ")",
          sorted(f["rule"] for f in findings) == ["root-change", "root-token"] and len(posts) == 1, (findings, summary))
if _old is None:
    RULES.pop("root_changes", None)
else:
    RULES["root_changes"] = _old

print("vault-audit-watch tests: ran %d checks, %d failed" % (ran, len(failures)))
sys.exit(1 if failures or ran < 165 else 0)
