#!/usr/bin/env python3
"""Read Vault's audit lines from Loki and report the writes nobody is expected to make.

  vault-audit-watch           read the lines since the last run, report findings
  vault-audit-watch --check   read the same window, print findings, post nothing, keep the cursor

Vault on 223 sends every request to a syslog audit device. The journal shipper there pushes the
lines to Loki within seconds, so the record leaves the Vault host before anyone on it can edit it.
A timer on the metrics host runs this script. It never talks to Vault and holds no Vault token.

WHAT IT REPORTS. The rules file lists the privileged paths (policies, auth roles, mounts, audit
devices, token creation) and, per caller, the writes that caller may make. The gate is deny by
default: a privileged write by a caller with no matching row is a finding. So is any use of a
root token, a request from an address the rules do not list, and a window with no audit lines
at all. A finding is one line: the rule, the caller, the operation, the path and the address.

MODES. `observe` pushes each finding to Loki as an event and prints it. `page` also sends one
Discord DM per run. Start in observe, read a day of findings, add the rows the lab needs, then page.

SPLIT LINES. The journal on 223 cuts an audit line longer than 2000 characters into two or more
entries, and nearly half of Vault's responses are that long. So the query asks for every line of
the unit, and the watch joins a cut line to the entries stamped within a second after it before
it parses anything. It judges every join that makes a whole line, not only the nearest, because a
pushed line can sit between two real parts (see Joiner). A first part with no rest, and a rest
that no first part used, each count as unparsed. Vault's own log lines and its audit request
entries share the unit: the watch counts them and judges neither.

WHAT IT CANNOT SEE. Loki takes pushes with no authentication, so another host could add fake
lines. Every distinct line is judged, so a fake line can raise a finding and cannot stand in for
a real one. The syslog copy is best effort: journald drops lines above its rate limit, and Vault
serves a request that the file device alone recorded. A caller who floods Vault can therefore
lose lines from this copy, and the file on 223 still holds them. A stopped shipper shows as the
`silence` finding, not as a clean run, unless a host on the LAN pushes fake lines meanwhile:
Loki takes pushes without a credential, and any fresh line resets the silence clock.

THE LAST LINE SAYS WHAT WAS EXAMINED: the window, the lines read, how many were new and how many
did not parse, the cut lines joined, the extra joins judged, the lines that are not audit responses, the requests judged, the privileged writes among them and the findings. An hour
with no line is the `silence` finding. A first run that reads no line proves nothing yet.
"""
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

LOKI = os.environ.get("VAULT_AUDIT_WATCH_LOKI", "http://127.0.0.1:3100")
OUT = os.environ.get("VAULT_AUDIT_WATCH_OUT", "")  # textfile metrics; empty writes none
RULES = os.environ.get("VAULT_AUDIT_WATCH_RULES", "/etc/vault-audit-watch/rules.json")
STATE = os.environ.get("VAULT_AUDIT_WATCH_STATE", "/var/lib/vault-audit-watch/state.json")
DISCORD_CURL = os.environ.get("VAULT_AUDIT_WATCH_DISCORD", "/etc/metric-alerts/discord.curl")
PAGE_SIZE = 2000
MAX_LINES = 50000       # lines a run. More than that is its own finding.
BODY_MAX = 24 << 20     # bytes read of one answer from Loki
MIN_PAGE = 30           # lines a page shrinks to when the lines are very large
FIRST_WINDOW = 900      # seconds read on the first run, when there is no cursor
LAG = 60                # a window ends this far behind now, so a line in flight is not skipped
SPLIT_AT = 2000         # characters at which the journal on 223 cuts a line; the rules can override it
HOLD_NS = 1_000_000_000  # the parts of one line are stamped microseconds apart; past this a part is not a rest
MAX_PARTS = 140         # Loki refuses a line over 256 KB, so no real line has more parts
MAX_CANDS = 32          # rows after a first part that are tried as its rest
MAX_NODES = 64          # joins tried for one first part
BUF_ROWS = 512          # rows held while their second passes; a flood past this closes the oldest early
BUF_BYTES = 16 << 20
JWT_NAME = "jwt-github-"  # Vault names a JWT login "<mount path>-<user claim>"


class Crowd(Exception):
    """A full page of lines shares one timestamp, so the rows past the page cannot be reached."""

    def __init__(self, ts, page=PAGE_SIZE):
        Exception.__init__(self, "%d or more lines share one timestamp (a page holds fewer when the lines are very large)" % page)
        self.ts = ts
MAX_DM = 1900
EVENT_CHUNK = 200  # findings per Loki push
EVENT_BYTES = 512 * 1024  # and bytes per push; Loki refuses a push over 4 MB
EVENT_FIELD = 400  # characters kept of one field of a finding
MAX_FINDINGS = 2000  # findings recorded from one run; the rest are counted
WRITES = {"create", "update", "delete", "patch"}


PLAIN_PATH = re.compile(r"[a-z0-9._/-]+\Z")


def loki_range(query, start_ns, end_ns, opener=urllib.request.urlopen):
    """Yield (timestamp_ns, line) oldest first. Raises when Loki does not answer.

    Memory is bounded: one answer is read up to BODY_MAX bytes. A page of very large lines (any
    host can push them) is asked for again with fewer lines, down to MIN_PAGE. Loki refuses a
    line over 256 KB, so a page of MIN_PAGE lines always fits.
    """
    count, limit = 0, PAGE_SIZE
    while start_ns < end_ns:
        url = "%s/loki/api/v1/query_range?%s" % (LOKI, urllib.parse.urlencode({
            "query": query, "start": str(start_ns), "end": str(end_ns),
            "limit": str(limit), "direction": "forward"}))
        with opener(url, timeout=20) as resp:
            raw = resp.read(BODY_MAX + 1)
        if len(raw) > BODY_MAX:
            if limit <= MIN_PAGE:
                raise RuntimeError("a page of %d lines is over %d MB" % (limit, BODY_MAX >> 20))
            limit = max(MIN_PAGE, limit // 8)
            continue
        body = json.loads(raw)
        del raw
        if not isinstance(body, dict) or body.get("status") != "success":
            raise RuntimeError("Loki query failed: %s" % str(body)[:200])
        rows = sorted((int(ts), line) for s in body["data"]["result"] for ts, line in s["values"])
        del body
        for row in rows:
            yield row
        count += len(rows)
        if len(rows) < limit:
            return
        if count >= MAX_LINES:
            raise OverflowError("more than %d lines in one window" % MAX_LINES)
        # Start the next page AT the last timestamp, not after it: rows that share it may not all
        # have fit in this page. The caller drops the repeats. When one timestamp fills a whole
        # page, the rest of its rows are out of reach, and the caller must say so: a silent step
        # would let a crowd of fake lines hide a real one.
        if rows[-1][0] == rows[0][0]:
            raise Crowd(rows[-1][0], limit)
        start_ns = rows[-1][0]
        limit = min(PAGE_SIZE, limit * 2)  # grow back after a page that fit


def whole(text):
    """True when the text from its first brace on is one JSON object."""
    start = text.find("{")
    if start < 0:
        return False
    try:
        return isinstance(json.loads(text[start:]), dict)
    except (ValueError, RecursionError):
        return False


class Joiner:
    """Put back together the audit lines the journal cut.

    feed() takes Loki's rows oldest first and returns the rows to judge. A first part is a line of
    exactly the cut length that opens an object and is not a whole object. Its rest is a row, or a
    run of rows, stamped within HOLD_NS after it that makes it a whole object.

    Anyone on the LAN can push a row to Loki, so a pushed row can sit between two real parts. No
    stamp or text tells a real rest from a pushed one. So the joiner returns EVERY join that makes
    a whole object, not the nearest one: the real first part and the real rest are both in Loki,
    so their join is always among the rows judged. A pushed row can add a judged line and cannot
    take the real one away, which is the rule the watch already keeps for whole lines.

    The price is that two real cut lines in the same second can also join across each other, and
    that join is judged too. It can raise a finding for a write Vault refused or for the wrong
    caller. The summary counts these extra joins.

    A first part with no rest, a rest no first part used, and a first part with more rows after it
    than the joiner tries are returned as they are. The caller counts each as unparsed and still
    reports a write it names.
    """

    def __init__(self, split_at=SPLIT_AT):
        self.n = split_at
        self.buf = []  # [timestamp, line, is a first part, used by a join]
        self.size = 0
        self.raw = set()
        self.joined = 0
        self.extra = 0

    def full(self, line):
        return bool(self.n) and (len(line) == self.n or len(line.encode("utf-8", "surrogatepass")) == self.n)

    def first(self, line):
        at = line.find("{")
        return self.full(line) and 0 <= at <= 40 and '"' not in line[:at] and line[at:at + 2] == '{"' and not whole(line)

    def feed(self, ts, line):
        # Paging repeats the rows at a page's last timestamp. A repeat must not reach the buffer,
        # where it would read as a second part.
        key = line_key(ts, line)
        if key in self.raw:
            return []
        self.raw.add(key)
        if not self.n:
            return [(ts, line)]
        row = [ts, line, self.first(line), False]
        at = len(self.buf)
        if row[2]:
            # Rows that share a timestamp come sorted by text, so a rest can sort before its first part.
            while at and self.buf[at - 1][0] == ts and not self.buf[at - 1][2]:
                at -= 1
        self.buf.insert(at, row)
        self.size += len(line)
        out = []
        while self.buf and (self.buf[0][0] + HOLD_NS < ts or len(self.buf) > BUF_ROWS or self.size > BUF_BYTES):
            out += self.close()
        return out

    def close(self):
        """Take the oldest row out of the buffer and return what there is to judge of it."""
        row = self.buf.pop(0)
        self.size -= len(row[1])
        ts, line, is_first, used = row
        if not is_first:
            return [] if used else [(ts, line)]
        prefix = line[:line.find("{")]
        near = [r for r in self.buf if r[0] <= ts + HOLD_NS]
        cands = near[:MAX_CANDS]
        found, state = [], {"nodes": 0, "cut": len(near) > MAX_CANDS}

        def walk(text, start, path):
            for i in range(start, len(cands)):
                state["nodes"] += 1
                if state["nodes"] > MAX_NODES:
                    state["cut"] = True
                    return
                rest = cands[i][1]
                rest = rest[len(prefix):] if prefix and rest.startswith(prefix) else rest
                both = text + rest
                if whole(both):
                    found.append(both)
                    for r in path + [cands[i]]:
                        r[3] = True
                elif self.full(cands[i][1]) and len(path) + 2 < MAX_PARTS:
                    walk(both, i + 1, path + [cands[i]])

        walk(line, 0, [])
        if found:
            self.joined += 1
            self.extra += len(found) - 1
        out = [(ts, text) for text in found]
        if not found or state["cut"] or used:
            # Not joined, or not every join was tried, or another first part used this row as a
            # middle part: the row is also judged alone, which reports a write it names.
            out.append((ts, line))
        return out

    def flush(self):
        out = []
        while self.buf:
            out += self.close()
        return out

    def finish(self, reached, floor):
        """End a read at `reached`. Returns (rows to judge, new end or None, keys to remember).

        A first part stamped within HOLD_NS of the end may have its rest past the end. Nothing
        from that part on is judged: the read ends at that part, and the next run reads it again
        with what follows. Rows after it that an earlier first part already used are remembered,
        so the next run does not judge them again as rows with no first part. The end only moves
        back to a part newer than `floor`, so every run still gets further than the last.
        """
        cut = next((i for i, r in enumerate(self.buf) if r[2] and reached - r[0] < HOLD_NS and r[0] > floor), None)
        if cut is None:
            return self.flush(), None, []
        end = self.buf[cut][0]
        out = []
        for _ in range(cut):
            out += self.close()
        keep = [line_key(r[0], r[1]) for r in self.buf if r[3]]
        self.buf, self.size = [], 0
        return out, end, keep


AUDIT_MARK = re.compile(r'"type"\s*:\s*"(?:request|response)"|"(?:auth|request|response)"\s*:\s*\{|"operation"\s*:')


def sort_line(text):
    """("other" | "request" | "audit", parsed). Only an "audit" row is judged.

    The query returns every line of Vault's unit. "other" is Vault's own log line. "request" is the
    audit entry Vault writes before it answers: the response entry carries the same fields and the
    outcome, so the watch judges that one. Anything else that looks like an audit entry is "audit",
    and a parsed value of None means it could not be read, which the caller counts as unparsed.
    """
    start = text.find("{")
    entry = False  # False: not JSON, which a rest with no brace in it is too
    if start >= 0:
        try:
            entry = json.loads(text[start:])
        except (ValueError, RecursionError):
            entry = False
    if entry is False and not AUDIT_MARK.search(text):
        return "other", None
    if entry is not False:
        if not isinstance(entry, dict):
            return "other", None
        if entry.get("type") == "request" and isinstance(entry.get("request"), dict):
            return "request", None
        if entry.get("type") != "response" and "request" not in entry and "auth" not in entry:
            return "other", None
    try:
        return "audit", parse(text)
    except Exception:  # noqa: BLE001 - one hostile line must not stop the lines behind it
        return "audit", None


def parse(line):
    """One audit response as a flat dict, or None for a line that does not parse as one.

    sort_line() passes only lines that look like an audit entry, so the caller counts a None as unparsed.
    """
    start = line.find("{")
    if start < 0:
        return None
    try:
        e = json.loads(line[start:])
    except (ValueError, RecursionError):  # a deeply nested line raises RecursionError
        return damaged(line[start:])
    if not isinstance(e, dict) or e.get("type") != "response":
        return None
    # Anyone on the LAN can push a line to Loki. A field of the wrong type must make the line
    # unparsed (which is a finding), never an exception that stops every later run at this line.
    req, auth = e.get("request") or {}, e.get("auth") or {}
    if not isinstance(req, dict) or not isinstance(auth, dict):
        return None
    meta = auth.get("metadata") or {}
    if not isinstance(meta, dict):
        return None
    pols = []
    for key in ("policies", "token_policies"):
        got = auth.get(key) or []
        if not isinstance(got, list) or not all(isinstance(p, str) for p in got):
            return None
        pols += got
    out = {
        "id": req.get("id"), "op": req.get("operation"), "path": req.get("path"), "addr": req.get("remote_address"),
        "role": meta.get("role"), "role_name": meta.get("role_name"), "name": auth.get("display_name"),
    }
    out = {k: "" if v is None else v for k, v in out.items()}
    if not all(isinstance(v, str) for v in out.values()):
        return None
    # Printable ASCII only from here on. A lone surrogate cannot be written to a log, to Loki or
    # to Discord, and Discord counts an emoji as two characters. Vault's own paths, roles and
    # policy names are ASCII; anything else shows as "?".
    out = {k: plain(v) for k, v in out.items()}
    pols = [plain(p) for p in pols]
    out.update(error=bool(e.get("error")), policies=sorted(set(pols)), authenticated=bool(pols or out["name"]))
    return out


OP_RE = re.compile(r'"operation"\s*:\s*"([a-z]{1,12})"')
# No closing quote and escapes allowed: a long or escaped path must still give its first 300
# characters, which is what the privileged globs are matched against.
PATH_RE = re.compile(r'"path"\s*:\s*"((?:[^"\\]|\\.){1,300})')
ADDR_RE = re.compile(r'"remote_address"\s*:\s*"([^"\\]{1,60})"')


def damaged(text):
    """A write pulled out of a line that is not JSON any more, or None.

    The shipper on 223 rewrites credential-shaped text, and a caller can put such text in a
    request to break their own line. The caller of a broken line cannot be trusted, so it gets
    a name no allowed row can match, and the line still counts as unparsed.
    """
    ops = [m.group(1) for m in OP_RE.finditer(text)]
    paths = [plain(m.group(1)) for m in PATH_RE.finditer(text)][:50]
    addr = ADDR_RE.search(text)
    op = next((o for o in ops if o in WRITES), None)
    if not op or not paths:
        return None
    # Every "path" in the line is kept: token metadata comes before the request in Vault's key
    # order, and a caller could plant a harmless "path" there. evaluate() takes a privileged one.
    return {"id": "", "op": op, "path": paths[-1], "paths": paths, "addr": plain(addr.group(1)) if addr else "",
            "role": "", "role_name": "", "name": "", "error": False, "policies": [], "authenticated": False, "damaged": True}


def plain(text, limit=300):
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in text[:limit])


def caller(r):
    """A stable name for who made the request: the auth role, else the policy set.

    Token metadata is not proof of a login: whoever creates a token or an AppRole secret id can
    set `role` in its metadata. Vault builds a token's display name from the auth mount's path,
    and a token made with auth/token/create always starts with "token". So a role counts only
    beside the display name its own mount writes: "jwt-github-<actor>" or "approle". Mounting
    another method under such a name takes a sys/auth write, which is itself a finding.
    """
    if r.get("damaged"):
        return "unreadable-line"
    if "root" in r["policies"]:
        return "root"
    if r["role"] and r["name"].startswith(JWT_NAME):
        return "role:" + r["role"]
    if r["role_name"] and r["name"] == "approle":
        return "role:" + r["role_name"]
    if r["policies"]:
        # Capped: a fake line can carry thousands of policy names, and this text goes in a finding.
        return ("policies:" + ",".join(p for p in r["policies"] if p != "default"))[:300]
    return "unauthenticated"


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def evaluate(requests, rules):
    """Return (findings, privileged_count). A finding is a dict with rule, caller, op, path, addr."""
    findings, privileged = [], 0
    known = set(rules.get("known_addresses") or [])
    allowed = rules.get("allowed") or {}
    announce = set(rules.get("announce") or [])
    for r in requests:
        if r.get("damaged"):
            hit = [p for p in r["paths"] if matches(p, rules.get("privileged_paths") or [])]
            r = dict(r, path=hit[0]) if hit else r
        who = caller(r)
        base = {"caller": who, "op": r["op"], "path": r["path"], "addr": r["addr"]}
        # A root token and a strange address are worth a line even when Vault refused the request.
        if who == "root":
            findings.append(dict(base, rule="root-token"))
        if known and r["addr"] and r["addr"] not in known:
            findings.append(dict(base, rule="unknown-address"))
        if r["error"]:
            continue  # a refused write changed nothing
        # No skip for a request with no token: Vault serves sys/generate-root and sys/rekey
        # unauthenticated, and no caller has a row for them.
        if r["op"] in WRITES and matches(r["path"], rules.get("privileged_paths") or []):
            privileged += 1
            # Vault lowercases a policy or role name after it checks the path, so a write to
            # `.../Vault-Config-Apply` lands on vault-config-apply and slips past a policy stanza
            # that names it. It trims spaces the same way (` vault-config-apply`). No routine
            # writer uses a capital, a space or any character outside a plain name, so no row
            # allows one.
            shouted = not PLAIN_PATH.match(r["path"])
            if who != "root" and (shouted or not matches(r["path"], allowed.get(who) or [])):
                findings.append(dict(base, rule="privileged-write"))
            elif who in announce:
                # Expected, and still said: this caller's token can write most policies, so each
                # use of it is reported from Vault's own record, whatever the runner did.
                findings.append(dict(base, rule="admin-apply"))
    return findings, privileged


def collapse(findings):
    """Group identical findings, so one Terraform apply reads as a few lines with counts."""
    seen = {}
    for f in findings:
        # A root session touches many paths. One line per address says it, and Loki has the rest.
        if f["rule"] == "root-token":
            key = (f["rule"], f["caller"], "requests", "any path", f["addr"])
        else:
            key = (f["rule"], f["caller"], f["op"], f["path"], f["addr"])
        seen[key] = seen.get(key, 0) + 1
    return [dict(rule=k[0], caller=k[1], op=k[2], path=k[3], addr=k[4], count=n) for k, n in sorted(seen.items())]


def text_of(f):
    times = "" if f.get("count", 1) == 1 else " (%d times)" % f["count"]
    if f["rule"] in ("silence", "overflow", "unreadable", "unparsed"):
        return "%s: %s" % (f["rule"], f["path"])
    return "%s: %s did %s on %s from %s%s" % (f["rule"], f["caller"], f["op"], f["path"], f["addr"] or "no address", times)


def push_events(findings, ts, env="lab", opener=urllib.request.urlopen):
    """Append findings to Loki as events. A failed push repeats on the next run that finds them.

    Loki refuses one push above its burst size (4 MB here), and a burst of fake lines can make
    that many findings. So the push goes in chunks, and stops at the first chunk Loki refuses.
    """
    values = []
    for i, f in enumerate(findings):
        f = {k: (v[:EVENT_FIELD] if isinstance(v, str) else v) for k, v in f.items()}
        line = json.dumps(dict(f, source="vault-audit-watch", env=env,
                               event_id=hashlib.sha256(("%s@%d" % (text_of(f), int(ts))).encode()).hexdigest()[:16]),
                          sort_keys=True)
        values.append([str(int(ts * 1e9) + i), line])
    stream = {"job": "events", "kind": "vault-audit", "source": "vault-audit-watch", "env": env}
    chunk, size = [], 0
    for value in values + [None]:
        if chunk and (value is None or len(chunk) >= EVENT_CHUNK or size + len(value[1]) > EVENT_BYTES):
            req = urllib.request.Request(LOKI + "/loki/api/v1/push", data=json.dumps({"streams": [{"stream": stream, "values": chunk}]}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with opener(req, timeout=10):
                    pass
            except Exception:  # noqa: BLE001
                return False
            chunk, size = [], 0
        if value is not None:
            chunk.append(value)
            size += len(value[1])
    return True


def post(text):
    """Post one DM through curl, which reads the channel URL and the bot token from a config file."""
    cmd = ["curl", "-sS", "-f", "-m", "10", "-o", "/dev/null", "-K", DISCORD_CURL,
           "-H", "Content-Type: application/json", "-d", json.dumps({"content": text})]
    return subprocess.run(cmd, check=False).returncode == 0


def dm_text(findings, summary):
    lines = ["**Vault audit watch**: %d finding%s" % (len(findings), "" if len(findings) == 1 else "s")]
    for f in findings:
        lines.append("- " + text_of(f))
    text, cut = "\n".join(lines), "\n- ... (cut; the rest is in Loki, kind=vault-audit)"
    summary = summary[:400]
    room = MAX_DM - len(summary) - len(cut) - 1  # Discord refuses a message over 2,000 characters
    if len(text) > room:
        text = text[:room].rsplit("\n", 1)[0] + cut
    return text + "\n" + summary


def load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def sound(state):
    """The state as read, or a marked empty one when a field has the wrong type."""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e19  # noqa: E731
    seen = state.get("seen") if isinstance(state, dict) else None
    ok = (isinstance(state, dict)
          and all(state.get(k) is None or num(state[k]) for k in ("cursor_ns", "last_line", "read_failures"))
          and (seen is None or (isinstance(seen, dict) and all(num(v) for v in seen.values()))))
    return state if ok else {"state_lost": True}


def line_key(ts, line):
    return hashlib.sha256(("%d %s" % (ts, line)).encode("utf-8", "surrogatepass")).hexdigest()[:20]


def run(rules, state, now, mode, read=loki_range, post_fn=post, event_fn=push_events, commit=True):
    """One pass. Returns (exit_code, summary, findings, new_state).

    A run reads forward from the cursor to LAG behind now, then looks back one silence limit
    before the cursor, so a line that the shipper delivers late, with its original timestamp, is
    still read. The state keeps a key for each line already judged, so the look-back raises
    nothing twice. Every distinct line is judged:
    a request id is not a key, because a fake line pushed to Loki could reuse one.
    """
    end_ns = int((now - LAG) * 1e9)
    # The look-back is as long as the silence limit: a shipper stall it cannot cover is then long
    # enough for `silence` to report.
    overlap_ns = int(int(rules.get("silence_seconds") or 3600) * 1e9)
    state = sound(state)
    first_run = not state.get("cursor_ns")
    cursor = int(state.get("cursor_ns") or (now - LAG - FIRST_WINDOW) * 1e9)
    old = state.get("seen") or {}
    lines, fresh, unparsed, requests, seen = 0, 0, 0, [], {}
    joined, extra, not_audit, audit_fresh = 0, 0, 0, 0
    findings = []
    reached = end_ns
    overlap_blind = False
    split_at = rules.get("split_at")
    split_at = split_at if isinstance(split_at, int) and not isinstance(split_at, bool) and split_at >= 0 else SPLIT_AT

    def take(ts, line):
        nonlocal fresh, unparsed, not_audit, audit_fresh
        key = line_key(ts, line)
        if key in seen:
            return
        seen[key] = ts
        if key in old:
            return
        fresh += 1
        kind, r = sort_line(line)
        if kind != "audit":
            # Vault's own log lines must not reset the silence clock: only audit entries prove the device works.
            audit_fresh += kind == "request"
            not_audit += 1
            return
        audit_fresh += 1
        if r is None or r.get("damaged"):
            unparsed += 1
        if r is not None:
            requests.append(r)

    try:
        # Forward first: the lines since the last run. This part always gets further than the
        # last run did, whatever else is in Loki.
        last_ts = cursor
        fwd = Joiner(split_at)
        crowded = False
        try:
            for ts, line in read(rules["query"], cursor, end_ns):
                last_ts = max(last_ts, ts)
                lines += 1
                for row in fwd.feed(ts, line):
                    take(*row)
        except OverflowError as err:
            # Judge what was read and resume from there. The cursor must not pass the unread tail.
            reached = last_ts
            findings.append({"rule": "overflow", "path": "%s; the next run resumes where this one stopped" % err})
        except Crowd as err:
            # The rows past the page at this timestamp cannot be read. Say so and step past them.
            reached = err.ts + 1
            crowded = True
            findings.append({"rule": "overflow", "path": "%s at %s UTC, and the ones past the first page were NOT checked; "
                                                         "read that second in Grafana" % (err, time.strftime("%H:%M:%S", time.gmtime(err.ts / 1e9)))})
        # A first part read in the last second of the window may have its rest just past the end.
        # finish() stops the read at that part, so the next run reads both.
        rows, back_to, keep = (fwd.flush(), None, []) if crowded else fwd.finish(reached, cursor)
        for row in rows:
            take(*row)
        if back_to is not None:
            reached = back_to
            for key in keep:
                seen[key] = reached
        joined += fwd.joined
        extra += fwd.extra
        # Then the look-back, for a line the shipper delivered late with its original timestamp.
        # It is a second look at lines already judged, so when it is too large to read, the watch
        # says so once and keeps going forward.
        if not first_run:
            try:
                back = Joiner(split_at)
                try:
                    for ts, line in read(rules["query"], max(0, cursor - overlap_ns), cursor):
                        lines += 1
                        for row in back.feed(ts, line):
                            take(*row)
                finally:
                    for row in back.flush():
                        take(*row)
                    joined += back.joined
                    extra += back.extra
            except (OverflowError, Crowd) as err:
                said = state.get("overlap_blind")
                said = float(said) if isinstance(said, (int, float)) and not isinstance(said, bool) else 0.0
                overlap_blind = said if 0 < now - said < overlap_ns / 1e9 else now
                if overlap_blind == now:
                    findings.append({"rule": "overflow", "path": "%s in the look-back, so a line delivered late in the last "
                                                                 "%d minutes is not checked until the volume falls" % (err, overlap_ns // 60_000_000_000)})
    except Exception as err:  # noqa: BLE001 - an unread window must never look like a clean one
        summary = "vault-audit-watch: could not read Loki (%s). Nothing was examined." % str(err)[:160]
        fails = int(state.get("read_failures") or 0) + 1
        new = dict(state, read_failures=fails)
        if mode == "page" and fails >= int(rules.get("read_failures_before_page") or 3) and commit and not state.get("read_paged"):
            new["read_paged"] = post_fn("**Vault audit watch** cannot read Loki, so Vault writes are unwatched.\n" + summary[:1500])
        return 2, summary, [{"rule": "unreadable", "path": str(err)[:160]}], new

    found, privileged = evaluate(requests, rules)
    findings += collapse(found)
    if state.get("state_lost"):
        findings.append({"rule": "overflow", "path": "the watch's state file was unreadable, so it started again from the last "
                                                     "%d minutes; anything older and unread is NOT checked" % (FIRST_WINDOW // 60)})
    if unparsed:
        # The shipper rewrites credential-shaped text before a line leaves 223, which can break
        # the JSON. A line nobody could read is not a line that was checked.
        findings.append({"rule": "unparsed", "path": "%d audit lines did not parse, so they were not checked" % unparsed})

    # Silence. Vault answers requests all day (renewals, CI logins), so an empty stretch means the
    # shipper, the journal or the audit device stopped. One finding when it starts, not one a run.
    # A first run with no line starts the clock: it does not prove the pipeline works.
    last_line = now if audit_fresh else float(state.get("last_line") or now)
    silent_for = now - last_line
    limit = int(rules.get("silence_seconds") or 3600)
    silent = silent_for >= limit
    if silent and not state.get("silent"):
        findings.append({"rule": "silence", "path": "no Vault audit line reached Loki for %d minutes" % (silent_for // 60)})

    summary = ("vault-audit-watch: read %d lines from %s to %s UTC (%d not seen before, %d of those unparsed; "
               "%d cut lines joined, %d extra joins judged, %d not audit responses); judged %d requests, %d privileged writes; %d findings; mode %s"
               % (lines, time.strftime("%H:%M:%S", time.gmtime((cursor if first_run else max(0, cursor - overlap_ns)) / 1e9)),
                  time.strftime("%H:%M:%S", time.gmtime(reached / 1e9)), fresh, unparsed, joined, extra, not_audit, len(requests),
                  privileged, len(findings), mode))
    keep_from = reached - overlap_ns
    kept = {k: ts for k, ts in list(old.items()) + list(seen.items()) if ts >= keep_from}
    new = {"cursor_ns": reached, "last_line": last_line, "silent": silent, "read_failures": 0, "seen": kept, "overlap_blind": overlap_blind}
    if not commit:
        return (1 if findings else 0), summary, findings, state
    # The watch's own notices go first, so a burst of findings cannot push them past the cut.
    own = ("overflow", "unparsed", "silence", "unreadable")
    findings = [f for f in findings if f["rule"] in own] + [f for f in findings if f["rule"] not in own]
    if len(findings) > MAX_FINDINGS:
        # Record the first ones and say how many were not. The cursor still moves: a burst this
        # large is its own alarm, and the audit lines stay in Loki to read.
        dropped = len(findings) - MAX_FINDINGS
        findings = findings[:MAX_FINDINGS] + [{"rule": "overflow", "path": "%d more findings from this run are NOT recorded; "
                                               "read the audit lines for this window in Grafana" % dropped}]
    delivered = event_fn(findings, now)
    if findings and mode == "page":
        note = "" if delivered else "; the findings could NOT be written to Loki, so read journalctl -u vault-audit-watch on metrics-240"
        delivered = post_fn(dm_text(findings, summary + note)) and delivered
    if findings and not delivered:
        # Keep the cursor and the seen set, so the same lines are judged and reported again.
        # Pin the cursor on a first run too, or the first window would slide past these lines.
        # Exit code 3 fails the unit: a pinned cursor behind a green unit would hide every later write.
        return 3, summary + "; delivery FAILED, the window stays unread", findings, dict(state, read_failures=0, read_paged=False, cursor_ns=cursor)
    return (1 if findings else 0), summary, findings, new


def main(argv):
    if argv[1:] not in ([], ["--check"]):
        print("usage: vault-audit-watch [--check]", file=sys.stderr)
        return 64
    rules = load(RULES, None)
    if not rules or not rules.get("query") or not rules.get("privileged_paths"):
        print("vault-audit-watch: %s is missing, unreadable or has no query or privileged_paths. Nothing was examined." % RULES,
              file=sys.stderr)
        return 2
    check = argv[1:] == ["--check"]
    state = load(STATE, None)
    if state is None or not isinstance(state, dict):
        # No file is a first run. A file that does not parse is a gap somebody should hear about.
        state = {"state_lost": True} if os.path.exists(STATE) else {}
    code, summary, findings, new = run(rules, state, time.time(), rules.get("mode") or "observe", commit=not check)
    for f in findings:
        print("FINDING " + text_of(f))
    print(summary)
    if not check:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(new, fh)
        os.replace(tmp, STATE)
    if code in (0, 1) and not check and OUT:
        # roles/metric-alerts pages when this is old or absent: a watch that is killed, pinned or
        # never started says nothing itself, in observe mode above all.
        try:
            with open(OUT + ".tmp", "w", encoding="utf-8") as fh:
                fh.write("# HELP vault_audit_watch_last_ok_run_timestamp_seconds When the watch last read its window and delivered what it found.\n"
                         "# TYPE vault_audit_watch_last_ok_run_timestamp_seconds gauge\n"
                         "vault_audit_watch_last_ok_run_timestamp_seconds %d\n" % time.time())
            os.chmod(OUT + ".tmp", 0o644)
            os.replace(OUT + ".tmp", OUT)
        except OSError as err:
            print("vault-audit-watch: could not write %s (%s)" % (OUT, err), file=sys.stderr)
            return 2
    # Findings are the script working, not failing. An unread window or an undelivered finding
    # fails the unit.
    return 2 if code in (2, 3) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
