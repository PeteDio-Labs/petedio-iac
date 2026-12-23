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
the unit. A cut line is judged from its first part alone: Vault writes the caller, the refusal
and the request before the response, so the first 2000 characters hold everything the rules
read, and a line pushed to Loki cannot change a first part that is already there (see Joiner).
A first part that cannot be read, and a rest that no first part accounts for, each count as
unparsed. Vault's own log lines and its audit request entries share the unit: the watch counts
them and judges neither, except a cut request entry, which reads the same as its response.

WHAT IT CANNOT SEE. Loki takes pushes with no authentication, so another host could add fake
lines. Every distinct line is judged, so a fake line can raise a finding and cannot stand in for
a real one. The syslog copy is best effort: journald drops lines above its rate limit, and Vault
serves a request that the file device alone recorded. A caller who floods Vault can therefore
lose lines from this copy, and the file on 223 still holds them. A stopped shipper shows as the
`silence` finding, not as a clean run, unless a host on the LAN pushes fake lines meanwhile:
Loki takes pushes without a credential, and any fresh line resets the silence clock.

THE LAST LINE SAYS WHAT WAS EXAMINED: the window, the lines read, how many were new and how many
did not parse, the cut lines judged, the lines that are not audit responses, the requests judged, the privileged writes among them and the findings. An hour
with no line is the `silence` finding. A first run that reads no line proves nothing yet.
"""
import calendar
import fnmatch
import hashlib
import json
import os
import re
import socket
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
# The hub's curl config, landed by the metric-alerts role on this host. When it exists, every DM goes
# to the Discord hub (pete-bot POST /v1/post), which records it under an AL- reference, holds a repeat
# of the same key for six hours and can be read through the lab MCP. Without it the DM goes straight
# to Discord, as before.
HUB_CURL = os.environ.get("VAULT_AUDIT_WATCH_HUB", "/etc/metric-alerts/hub.curl")
PAGED_MAX = 1000  # findings the repeat window remembers
HUB_KEY = {"key": "vault-audit-watch"}  # set per run from the findings, so a new finding is a new key
PAGE_SIZE = 2000
MAX_LINES = 50000       # lines a run. More than that is its own finding.
BODY_MAX = 24 << 20     # bytes read of one answer from Loki
MIN_PAGE = 30           # lines a page shrinks to when the lines are very large
FIRST_WINDOW = 900      # seconds read on the first run, when there is no cursor
LAG = 180               # a window ends this far behind now, so a line in flight is not skipped (was 60: on 2026-12-21 two lines paged as unparsed that a read 15 minutes later found whole)
SPLIT_AT = 2000         # the rules' split_at: 0 turns the joiner off, any other value leaves it on
HOLD_NS = 1_000_000_000  # the parts of one line are stamped microseconds apart; past this a part is not a rest
MAX_PARTS = 140         # Loki refuses a line over 256 KB, so no real line has more parts
MAX_CANDS = 160         # rows after a first part that are tried as its next part; more than MAX_PARTS
MAX_NODES = 1024        # next parts tried for one first part whose request did not end in it
MAX_DEPTH = 4           # parts a request may span before the watch stops looking
PARSE_FLOOR = 2048      # bytes charged for one parse of a shorter text
JOIN_BYTES = 256 << 20  # bytes parsed for cut lines in one read; past this the rows are judged as they are
BUF_ROWS = 512          # rows held while their second passes; a flood past this closes the oldest early
BUF_BYTES = 16 << 20
JWT_NAME = "jwt-github-"  # Vault names a JWT login "<mount path>-<user claim>"


class Crowd(Exception):
    """A full page of lines shares one timestamp, so the rows past the page cannot be reached."""

    def __init__(self, ts, page=PAGE_SIZE):
        Exception.__init__(self, "%d or more lines share one timestamp (a page holds fewer when the lines are very large)" % page)
        self.ts = ts
MAX_DM = 1800  # the hub refuses a longer message (/v1/post), and a refused page pins the window: every later run fails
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


def fit(text):
    """"whole": one JSON object. "open": the start of one, cut short. "bad": neither.

    A text is open when the parser's only complaint is that the text ended: more text could still
    complete it. A complaint further back cannot be mended by more text.
    """
    start = text.find("{")
    if start < 0:
        return "bad"
    body = text[start:]
    try:
        return "whole" if isinstance(json.loads(body), dict) else "bad"
    except json.JSONDecodeError as err:
        return "open" if cut_short(err, len(body)) else "bad"
    except (ValueError, RecursionError):
        return "bad"


def cut_short(err, length):
    # "Unterminated string" names where the string began. A literal or an escape cut short
    # (tru, \u00) is reported at its own start, a few characters before the end.
    if err.msg.startswith("Extra data"):
        return False
    return err.msg.startswith("Unterminated string") or err.pos >= length - 8


DECODER = json.JSONDecoder()
SPACE = " \t\r\n"


def pairs(text, at):
    """Read the pairs of the object that opens at text[at], as far as they are complete.

    Returns (pairs, state, key, value_at). The state is "closed" (the object ends), "cut" (the
    text ends inside it) or "bad". When the text ends inside a value, key and value_at name that
    value, so the caller can read into it.
    """
    out, n = {}, len(text)
    i = at + 1
    while True:
        while i < n and text[i] in SPACE:
            i += 1
        if i >= n:
            return out, "cut", None, None
        if text[i] == "}" and not out:
            return out, "closed", None, None
        if text[i] != '"':
            return out, "bad", None, None
        try:
            key, i = json.decoder.scanstring(text, i + 1)
        except json.JSONDecodeError as err:
            return out, ("cut" if cut_short(err, n) else "bad"), None, None
        while i < n and text[i] in SPACE:
            i += 1
        if i >= n:
            return out, "cut", None, None
        if text[i] != ":":
            return out, "bad", None, None
        i += 1
        while i < n and text[i] in SPACE:
            i += 1
        if i >= n:
            return out, "cut", None, None
        try:
            value, end = DECODER.raw_decode(text, i)
        except json.JSONDecodeError as err:
            return out, ("cut" if cut_short(err, n) else "bad"), key, i
        except (ValueError, RecursionError):
            return out, "bad", None, None
        out.setdefault(key, value)  # Vault writes a key once; of a pushed line's two, the first counts
        i = end
        while i < n and text[i] in SPACE:
            i += 1
        if i >= n:
            return out, "cut", None, None
        if text[i] == "}":
            return out, "closed", None, None
        if text[i] != ",":
            return out, "bad", None, None
        i += 1


NEEDED = ("operation", "path", "remote_address")


def view(text):
    """What the start of a cut audit line says on its own.

    Returns ("view", line) when the text holds the caller and the request: `line` is an audit
    response made of the complete pairs, which parse() reads like any other. Returns ("open",
    None) when the text ends before the request does, and ("bad", None) when it is not the start
    of an object.

    Vault 2.0.1 writes an entry's keys in this order: auth, error, request, response, time, type.
    So the first 2000 characters hold who asked, whether Vault refused, and what was asked, and
    the long part that gets cut is the response. If a later Vault moves "error" behind "response",
    a refused write that is cut reads as a done one here, which is a false finding and never a
    missed one.
    """
    start = text.find("{")
    if start < 0:
        return "bad", None
    top, state, key, value_at = pairs(text, start)
    if state != "cut":
        return "bad", None  # a whole line is judged as a whole line, not here
    req = top.get("request")
    if req is None and key == "request" and text[value_at:value_at + 1] == "{":
        req, inner, _, _ = pairs(text, value_at)
        if inner == "bad":
            return "bad", None
        if not all(k in req for k in NEEDED):
            return "open", None
    if not isinstance(req, dict):
        return ("open", None) if req is None else ("bad", None)
    entry = dict(top, request=req, type="response")
    try:
        return "view", json.dumps(entry)
    except (TypeError, ValueError):
        return "bad", None


class Joiner:
    """Judge the audit lines the journal cut, from their first parts.

    feed() takes Loki's rows oldest first and returns rows to judge as (timestamp, text, cut).
    A first part is a line that opens an object and is the start of one, cut short.

    Anyone on the LAN can push a row to Loki, so a pushed row can sit between two real parts, and
    no stamp or text tells a real rest from a pushed one. A join of parts can therefore be forged.
    A real first part cannot: it is in Loki, and a push cannot change it. So a cut line is judged
    from what its first part says alone (view): the caller, the refusal and the request. The row
    returned for it has cut=True. Nothing a later row says changes that judgement.

    When the first part ends before the request does, the watch tries each row stamped within
    HOLD_NS after it as the next part, and judges every one that completes the request. The real
    next part is among them, so the real request is among the rows judged.

    Parts are still joined, only to count: a rest that some first part accounts for is not
    reported, and a rest that none accounts for is returned as it is, which the caller counts as
    unparsed. A row that is a whole line is always returned, whatever join used it.

    What this costs: Vault writes a request entry before each response, and a cut request entry
    has the same first part as its response. The caller drops the twin. A request entry carries no
    refusal, so a refused privileged write whose request entry is cut is reported as a write.
    """

    def __init__(self, split_at=SPLIT_AT, budget=None):
        self.n = split_at
        self.budget = budget if budget is not None else [0]  # shared by the reads of one run
        self.buf = []  # [timestamp, line, is a first part, accounted for by a join]
        self.size = 0
        self.raw = set()
        self.joined = 0     # first parts whose rest was found
        self.viewed = 0     # first parts judged
        self.work = 0       # bytes parsed for views and joins so far
        self.spent = False  # the read used its budget: from here on every row is returned as it is
        self.short = 0      # first parts not judged because the budget or the row limit ran out

    def first(self, line):
        """A first part: a line that opens an object and is the start of one, cut short.

        The length is not part of the test. The first deploy showed that the parts Loki holds are
        not the 2000 characters the journal showed on 223 (the shipper rewrites some text on the
        way), and the watch read none of them. What makes a first part is its shape: text that
        parses as far as it goes and stops inside the object.
        """
        at = line.find("{")
        return 0 <= at <= 40 and '"' not in line[:at] and line[at:at + 2] == '{"' and fit(line) == "open"

    def feed(self, ts, line):
        # Paging repeats the rows at a page's last timestamp. A repeat must not reach the buffer,
        # where it would read as a second part.
        key = line_key(ts, line)
        if key in self.raw:
            return []
        self.raw.add(key)
        if not self.n:
            return [(ts, line, False)]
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

    def charge(self, text):
        """Count the bytes about to be parsed. False once the read's budget is used up."""
        if self.spent:
            return False
        # A parse costs time however short the text is, so a short text is charged a floor. Without
        # it a crowd of two-character rows, each a first part, buys a thousand parses for six bytes.
        cost = max(len(text), PARSE_FLOOR)
        self.work += cost
        self.budget[0] += cost
        self.spent = self.budget[0] > JOIN_BYTES
        return not self.spent

    def close(self):
        """Take the oldest row out of the buffer and return what there is to judge of it."""
        row = self.buf.pop(0)
        self.size -= len(row[1])
        ts, line, is_first, used = row
        if not is_first:
            # A row that is a whole line is always judged, whatever join counted it as a part: a
            # pushed first part and a pushed "}" around a real line of the cut length must not
            # take that line out of the rows judged.
            return [] if used and not whole(line) else [(ts, line, False)]
        prefix = line[:line.find("{")]
        near = [r for r in self.buf if r[0] <= ts + HOLD_NS]
        cands = near[:MAX_CANDS]

        def rest_of(r):
            return r[1][len(prefix):] if prefix and r[1].startswith(prefix) else r[1]

        out, state = [], {"nodes": 0, "cut": False}

        def look(text, start, depth):
            # The request did not end in `text`: try each later row as the next part.
            if len(near) > MAX_CANDS:
                state["cut"] = True
            for i in range(start, len(cands)):
                state["nodes"] += 1
                both = text + rest_of(cands[i])
                if state["nodes"] > MAX_NODES or not self.charge(both):
                    state["cut"] = True
                    return
                kind, rec = view(both)
                if kind == "view":
                    out.append((ts, rec, True))
                elif kind == "open" and depth < MAX_DEPTH:
                    look(both, i + 1, depth + 1)
                elif kind == "bad" and whole(both):
                    out.append((ts, both, False))  # the line ended before any request: judge it whole

        # Reading the first part itself is never budgeted: it is one parse of one line, and it is
        # what keeps a real write judged by its real caller in the middle of a crowd.
        kind, rec = view(line)
        if kind == "view":
            out.append((ts, rec, True))
        elif kind == "open":
            if self.spent:
                state["cut"] = True
            else:
                look(line, 0, 1)
            if out and damaged(line[line.find("{"):]):
                # The first part ends inside its request and already names a write. A later row
                # finished the request, and that row may be a pushed one. If the real rest was
                # lost on the way, nothing else would name this write, so the part is judged as it
                # is too: unparsed, and the write reported with no trusted caller.
                out.append((ts, line, False))
        if out:
            self.viewed += 1
        if state["cut"]:
            self.short += 1
        if (not out or state["cut"]) and (ts, line, False) not in out:
            out.append((ts, line, False))  # not judged, or not every next part tried: unparsed, and a write it names is reported
        # Join for the count only: take each later row that still fits, skip one that does not.
        text, took = line, []
        for r in cands:
            both = text + rest_of(r)
            if not self.charge(both):
                break
            kind = fit(both)
            if kind == "whole":
                self.joined += 1
                for x in took + [r]:
                    x[3] = True
                break
            if kind == "open" and len(took) + 2 < MAX_PARTS:
                text = both
                took.append(r)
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
        with what follows. Rows after it that an earlier first part already accounted for are
        remembered, so the next run does not report them as rows with no first part. The end only
        moves back to a part newer than `floor`, so every run still gets further than the last.
        """
        cut = next((i for i, r in enumerate(self.buf) if r[2] and reached - r[0] < HOLD_NS and r[0] > floor), None)
        if cut is None:
            return self.flush(), None, []
        end = self.buf[cut][0]
        out = []
        for _ in range(cut):
            out += self.close()
        keep = [line_key(r[0], r[1]) for r in self.buf if r[3] and not r[2] and not whole(r[1])]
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
        "chg": meta.get("chg"), "pet": meta.get("pet"),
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


ROOT_WINDOW_MAX = 4 * 3600  # a declared root change is at most four hours long
CHG_ID = re.compile(r"CHG-\d{4,}\Z")
PET_ID = re.compile(r"PET-\d+\Z")


def root_changes(rules):
    """The declared root changes that are well formed: (chg, pet, address, from, until).

    A change comes from rules.json, which Ansible lands from a reviewed pull request, never from
    Vault or Loki. It names a change ID from petedio-pm's registry, the PET item, the address the
    session comes from and a window of hours. An entry with a bad ID, a missing address, a time that
    does not parse, a window that runs backwards or lasts over ROOT_WINDOW_MAX is dropped, so a typo
    pages instead of hiding root.
    """
    out = []
    for c in rules.get("root_changes") or []:
        try:
            chg, pet, addr = c["chg"], c["pet"], c["addr"]
            start = calendar.timegm(time.strptime(c["from"], "%Y-%m-%dT%H:%M:%SZ"))
            end = calendar.timegm(time.strptime(c["until"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, TypeError, ValueError):
            continue
        if (isinstance(chg, str) and CHG_ID.match(chg) and isinstance(pet, str) and PET_ID.match(pet)
                and isinstance(addr, str) and addr and 0 < end - start <= ROOT_WINDOW_MAX):
            out.append((chg, pet, addr, start, end))
    return out


CLOSED_QUERY = '{job="events", source="change-feed", kind="change.closed"}'
CLOSED_LOOKBACK = 30 * 86400  # how far one run reads. What it learns is kept in state, so Loki's retention does not matter
CLOSED_KEEP = 500  # closed changes kept in state
EXEMPT_KEEP_S = 24 * 3600  # how long a request that was let through is judged again when a close arrives
EXEMPT_MAX = 500


def closed_changes(read, now):
    """The change IDs the change feed says are closed, as {chg: earliest close time in seconds}. Raises when Loki fails.

    The feed is petedio-pm's registry, pushed to Loki by its change-feed job (PET-1094). It can only
    take trust away here: a root change is already declared in rules.json from a reviewed pull request,
    and a closed change cannot take new work (docs/changes.md). A forged "closed" line makes root page,
    which is the safe way to be wrong. A forged "opened" line is not read at all.
    """
    out = {}
    for _, line in read(CLOSED_QUERY, int((now - CLOSED_LOOKBACK) * 1e9), int(now * 1e9)):
        try:
            d = json.loads(line)
            chg, at = d["change_id"], calendar.timegm(time.strptime(d["at"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(chg, str) and CHG_ID.match(chg) and d.get("kind") == "change.closed":
            out[chg] = min(at, out.get(chg, at))
    return out


def keep_closed(closed, needed):
    """The closes to keep in state: every one a declared change or a tracked request refers to, then the
    newest others up to CLOSED_KEEP. A cut by age alone could drop the close of a change still declared."""
    need = set(needed)
    kept = {k: v for k, v in closed.items() if k in need}
    for k, v in sorted(closed.items(), key=lambda kv: kv[1], reverse=True):
        if len(kept) >= max(CLOSED_KEEP, len(need)):
            break
        kept.setdefault(k, v)
    return kept


def declared_change(r, changes, closed=None):
    """The (chg, pet) of the declared change this root request belongs to, else None.

    `closed` is the feed's closed changes. A request at or after its change's close does not match.
    None means the feed could not be read, and then no declared change is honoured: root pages.

    The token must carry the change ID and the PET key in its metadata, come from the declared
    address, and be seen inside the window. A root token with no metadata never matches.
    """
    at = r.get("ts")
    if not isinstance(at, (int, float)) or closed is None:
        return None
    for chg, pet, addr, lo, hi in changes:
        if chg in closed and at >= closed[chg]:
            continue
        if r.get("chg") == chg and r.get("pet") == pet and r["addr"] == addr and lo <= at <= hi:
            return chg, pet
    return None


def evaluate(requests, rules, closed=None, exempt_out=None):
    """Return (findings, privileged_count). A finding is a dict with rule, caller, op, path, addr."""
    findings, privileged = [], 0
    known = set(rules.get("known_addresses") or [])
    allowed = rules.get("allowed") or {}
    announce = set(rules.get("announce") or [])
    changes = root_changes(rules)
    for r in requests:
        if r.get("damaged"):
            hit = [p for p in r["paths"] if matches(p, rules.get("privileged_paths") or [])]
            r = dict(r, path=hit[0]) if hit else r
        who = caller(r)
        base = {"caller": who, "op": r["op"], "path": r["path"], "addr": r["addr"]}
        # A root token and a strange address are worth a line even when Vault refused the request.
        if who == "root":
            # Root that carries a declared change ID, from the declared address and inside its
            # window, is recorded with that ID and not paged. Every other root request is a
            # root-token finding, whatever else is declared.
            hit = declared_change(r, changes, closed)
            # A root write to a privileged path keeps its operation and path in the finding, so the repeat
            # window cannot hide it behind an earlier root read from the same address.
            priv = r["op"] in WRITES and not r["error"] and matches(r["path"], rules.get("privileged_paths") or [])
            findings.append(dict(base, rule="root-change", chg=hit[0], pet=hit[1]) if hit else dict(base, rule="root-token", scope=("%s %s" % (r["op"], r["path"])) if priv else ""))
            if hit and exempt_out is not None:
                # Remember the request that was let through, so a close that arrives later can judge it again.
                exempt_out.append({"chg": hit[0], "addr": r["addr"], "ts": r["ts"]})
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
    seen, scopes = {}, {}
    for f in findings:
        if f.get("scope"):
            scopes.setdefault((f["rule"], f["caller"], f["addr"]), set()).add(f["scope"])
        # A root session touches many paths. One line per address says it, and Loki has the rest.
        if f["rule"] == "root-change":
            key = (f["rule"], f["caller"], "requests " + f["chg"] + " " + f["pet"], "any path", f["addr"])
        elif f["rule"] == "root-token":
            key = (f["rule"], f["caller"], "requests", "any path", f["addr"])
        else:
            key = (f["rule"], f["caller"], f["op"], f["path"], f["addr"])
        seen[key] = seen.get(key, 0) + 1
    out = []
    for k, n in sorted(seen.items()):
        f = dict(rule=k[0], caller=k[1], op=k[2], path=k[3], addr=k[4], count=n)
        if k[0] == "root-token" and scopes.get((k[0], k[1], k[4])):
            # The root privileged writes in this session, kept for the repeat window and the event.
            whole_scope = sorted(scopes[(k[0], k[1], k[4])])
            f["scope"] = ";".join(whole_scope)[:EVENT_FIELD]  # display text, cut
            f["scope_id"] = hashlib.sha256("\n".join(whole_scope).encode()).hexdigest()[:16]  # identity, from every write
        if k[0] == "root-change":
            f["change_id"], f["pet"] = k[2].split(" ")[1:3]  # the field the change log reads
        out.append(f)
    return out


def text_of(f):
    times = "" if f.get("count", 1) == 1 else " (%d times)" % f["count"]
    if f["rule"] in ("silence", "overflow", "unreadable", "unparsed"):
        return "%s: %s" % (f["rule"], f["path"])
    scope = " [privileged: %s]" % f["scope"] if f.get("scope") else ""
    return "%s: %s did %s on %s from %s%s%s" % (f["rule"], f["caller"], f["op"], f["path"], f["addr"] or "no address", times, scope)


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


def post(text, severity="page"):
    """Post one DM through curl, which reads the channel URL and the bot token from a config file.
    With a hub config present the post goes to the hub as a page, keyed by what the findings say."""
    if os.path.exists(HUB_CURL):
        body = json.dumps({"from": "vault-audit-watch@" + socket.gethostname(), "message": text[:MAX_DM],
                           "severity": severity, "key": HUB_KEY["key"]})
        # -f makes a refused token or a down hub a non-zero exit, so the window stays unread and repeats.
        cmd = ["curl", "-sS", "-f", "-m", "10", "-o", "/dev/null", "-K", HUB_CURL,
               "-H", "Content-Type: application/json", "-d", body]
        return subprocess.run(cmd, check=False).returncode == 0
    cmd = ["curl", "-sS", "-f", "-m", "10", "-o", "/dev/null", "-K", DISCORD_CURL,
           "-H", "Content-Type: application/json", "-d", json.dumps({"content": text})]
    return subprocess.run(cmd, check=False).returncode == 0


def post_digest(text):
    """The quiet tier: the hub records the post and folds it into the digest, with no DM. Without a
    hub config there is no digest, so the post falls back to a DM rather than vanish."""
    return post(text, "digest")


def quiet(f, rules):
    """True when a finding belongs in the digest and not in a DM (PET-1027).

    Both tiers are opt-in lists in rules.json, so a rules file without them pages everything, as before.
    A digest finding is still written to Loki as an event, and the hub keeps the digest post."""
    if f["rule"] in (rules.get("digest_rules") or []):
        return True
    return f["rule"] == "root-token" and f.get("addr") in (rules.get("quiet_root_addresses") or [])


def finding_key(f):
    """What makes two findings the same one for the repeat window: the rule, caller, operation, path and address.

    An `unparsed` finding names how many lines did not parse. Two lines and four lines are the same
    problem, but ten times as many is a different one: unparsed lines are unchecked by definition, so a
    flood means the shipper broke or someone is hiding writes. The key holds the count's order of
    magnitude, not the count."""
    path = f.get("path", "")
    if f.get("rule") == "unparsed":
        path = re.sub(r"\d+", lambda m: "N10^%d" % (len(m.group(0).lstrip("0")) - 1), path)
    return hashlib.sha256(("%s|%s|%s|%s|%s|%s" % (f.get("rule"), f.get("caller", ""), f.get("op", ""), path,
                                                  f.get("addr", ""), f.get("scope_id", ""))).encode()).hexdigest()[:20]


def repeats(f, repeat):
    """True when the repeat window covers this finding. An entry is a rule name, or `rule:caller` to
    cover one caller only, so `privileged-write:unreadable-line` leaves every other write paging."""
    return f["rule"] in repeat or ("%s:%s" % (f["rule"], f.get("caller", ""))) in repeat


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
          and (seen is None or (isinstance(seen, dict) and all(num(v) for v in seen.values())))
          and (state.get("closed") is None or (isinstance(state["closed"], dict) and len(state["closed"]) <= 10 * CLOSED_KEEP
                                              and all(isinstance(k, str) and num(v) for k, v in state["closed"].items())))
          and (state.get("paged") is None or (isinstance(state["paged"], dict) and len(state["paged"]) <= PAGED_MAX
                                             and all(isinstance(k, str) and num(v) for k, v in state["paged"].items())))
          and (state.get("exempt") is None or (isinstance(state["exempt"], list) and len(state["exempt"]) <= 10 * EXEMPT_MAX
                                              and all(isinstance(e, dict) and isinstance(e.get("chg"), str) and isinstance(e.get("addr"), str)
                                                      and num(e.get("ts")) for e in state["exempt"]))))
    return state if ok else {"state_lost": True}


def line_key(ts, line):
    return hashlib.sha256(("%d %s" % (ts, line)).encode("utf-8", "surrogatepass")).hexdigest()[:20]


def run(rules, state, now, mode, read=loki_range, post_fn=post, event_fn=push_events, commit=True, digest_fn=None):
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
    cut_judged, short, not_audit, audit_fresh = 0, 0, 0, 0
    declared = root_changes(rules)
    # Read the closed changes every run and keep what is learned in state, so Loki's retention does not
    # decide whether a closed change stays closed. An unreadable feed honours no declared change (closed=None).
    known = {k: v for k, v in (state.get("closed") or {}).items() if CHG_ID.match(k)}
    closed, feed_note, feed_closed = dict(known), "", dict(known)
    try:
        for chg, at in closed_changes(read, now).items():
            feed_closed[chg] = min(at, feed_closed.get(chg, at))
        closed = dict(feed_closed)
    except Exception as err:  # noqa: BLE001 - an unread feed must not look like an open change
        if declared:
            closed, feed_note = None, "; the change feed could not be read (%s), so no declared root change was honoured" % str(err)[:80]
        else:
            closed = dict(known)
    twins = set()  # cut lines already judged in this run: a cut request entry and its response read the same
    findings = []
    reached = end_ns
    overlap_blind = False
    split_at = rules.get("split_at")
    split_at = split_at if isinstance(split_at, int) and not isinstance(split_at, bool) and split_at >= 0 else SPLIT_AT

    def take(ts, line, cut=False):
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
            # The line's Loki time, in seconds. Vault's own "time" can be cut off a long line.
            r["ts"] = int(ts) / 1e9 if str(ts).isdigit() else None
        if r is not None and cut and r["id"]:
            # The twin key carries the root-change decision too, so a forged twin that is tagged and
            # inside a window cannot make the watch drop a raw root twin that is not (PET-1060).
            twin = (r["id"], r["op"], r["path"], r["addr"], r["name"], r["role"], r["role_name"], tuple(r["policies"]), r["error"],
                    r.get("chg", ""), r.get("pet", ""), declared_change(r, declared, closed) if "root" in r["policies"] else None)
            if twin in twins:
                return
            twins.add(twin)
        if r is not None:
            requests.append(r)

    try:
        # Forward first: the lines since the last run. This part always gets further than the
        # last run did, whatever else is in Loki.
        last_ts = cursor
        budget = [0]
        fwd = Joiner(split_at, budget)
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
        cut_judged += fwd.viewed
        short += fwd.short
        # Then the look-back, for a line the shipper delivered late with its original timestamp.
        # It is a second look at lines already judged, so when it is too large to read, the watch
        # says so once and keeps going forward.
        if not first_run:
            try:
                back = Joiner(split_at, budget)
                try:
                    for ts, line in read(rules["query"], max(0, cursor - overlap_ns), cursor):
                        lines += 1
                        for row in back.feed(ts, line):
                            take(*row)
                finally:
                    for row in back.flush():
                        take(*row)
                    cut_judged += back.viewed
                    short += back.short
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

    exempt_new = []
    found, privileged = evaluate(requests, rules, closed, exempt_new)
    # A request let through in an earlier run is judged again when its change has since closed: the feed
    # lags a close by up to ten minutes. Requests at or after the close page like any raw root request.
    exempt_keep, late = {}, 0

    def remember(e):
        # One entry per change and address, holding the latest request time: a close that falls before any
        # earlier request also falls before the latest one, so the latest decides. That bounds the list by the
        # declared changes and addresses.
        k = (e["chg"], e["addr"])
        exempt_keep[k] = dict(e, ts=max(e["ts"], exempt_keep[k]["ts"])) if k in exempt_keep else dict(e)

    for e in [e for e in (state.get("exempt") or []) if isinstance(e, dict) and now - e["ts"] < EXEMPT_KEEP_S]:
        if closed is not None and e["chg"] in closed and e["ts"] >= closed[e["chg"]]:
            found.append({"rule": "root-token", "caller": "root", "op": "read", "path": "any path", "addr": e["addr"]})
            late += 1
        else:
            remember(e)
    for e in exempt_new:
        if now - e["ts"] < EXEMPT_KEEP_S:
            remember(e)
    exempt_keep = sorted(exempt_keep.values(), key=lambda e: e["ts"])
    exempt_overflow = max(0, len(exempt_keep) - EXEMPT_MAX)
    if exempt_overflow:
        # Fail closed: a let-through request the watch can no longer track would never be judged again.
        exempt_keep = exempt_keep[exempt_overflow:]
        findings.append({"rule": "overflow", "path": "%d let-through root request group(s) are NOT tracked for a later close; "
                                                     "read the audit lines in Grafana" % exempt_overflow})
    findings += collapse(found)
    if state.get("state_lost"):
        findings.append({"rule": "overflow", "path": "the watch's state file was unreadable, so it started again from the last "
                                                     "%d minutes; anything older and unread is NOT checked" % (FIRST_WINDOW // 60)})
    if short:
        # Normal traffic does not get here: a first part is judged on its own. This is a crowd of
        # rows shaped like parts, which only a push makes.
        findings.append({"rule": "overflow", "path": "%d cut lines were not judged from their first part, because the watch's limit on that work ran out; "
                                                     "a write in them is named without its caller; read this window in Grafana" % short})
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
               "%d cut lines judged from their first part, %d not audit responses); judged %d requests, %d privileged writes; %d findings; mode %s"
               % (lines, time.strftime("%H:%M:%S", time.gmtime((cursor if first_run else max(0, cursor - overlap_ns)) / 1e9)),
                  time.strftime("%H:%M:%S", time.gmtime(reached / 1e9)), fresh, unparsed, cut_judged, not_audit, len(requests),
                  privileged, len(findings), mode))
    summary += feed_note if feed_note else ("; change feed: %d closed change(s) known" % len(closed) if declared else "")
    summary += "; %d request(s) let through earlier now judged after a close" % late if late else ""
    keep_from = reached - overlap_ns
    kept = {k: ts for k, ts in list(old.items()) + list(seen.items()) if ts >= keep_from}
    new = {"cursor_ns": reached, "last_line": last_line, "silent": silent, "read_failures": 0, "seen": kept, "overlap_blind": overlap_blind,
           "closed": keep_closed(feed_closed, [c[0] for c in declared] + [e["chg"] for e in exempt_keep]), "exempt": exempt_keep}
    if not commit:
        return (1 if findings else 0), summary, findings, state
    # The watch's own notices go first, so a burst of findings cannot push them past the cut.
    own = ("overflow", "unparsed", "silence", "unreadable")
    # Unexpected writes next, ahead of the receipts for a tapped apply: a burst of `admin-apply` must not
    # push them off the end of the DM or past MAX_FINDINGS.
    urgent = ("privileged-write", "root-token")
    findings = ([f for f in findings if f["rule"] in own] + [f for f in findings if f["rule"] in urgent]
                + [f for f in findings if f["rule"] not in own + urgent])
    if len(findings) > MAX_FINDINGS:
        # Record the first ones and say how many were not. The cursor still moves: a burst this
        # large is its own alarm, and the audit lines stay in Loki to read.
        dropped = len(findings) - MAX_FINDINGS
        findings = findings[:MAX_FINDINGS] + [{"rule": "overflow", "path": "%d more findings from this run are NOT recorded; "
                                               "read the audit lines for this window in Grafana" % dropped}]
    delivered = event_fn(findings, now)
    # A root-change finding is recorded in Loki above, with its change ID, and stays out of the page
    # and the exit code.
    loud = [f for f in findings if f["rule"] != "root-change"]
    soft = [f for f in loud if quiet(f, rules)]
    loud = [f for f in loud if not quiet(f, rules)]
    # Repeat window: a finding in repeat_rules that already paged inside the window goes to the digest.
    # A different address, caller, operation or path is a different finding and pages at once.
    window = float(rules.get("repeat_window_seconds") or 0)
    repeat = set(rules.get("repeat_rules") or [])
    paged = {k: v for k, v in (state.get("paged") or {}).items() if now - v < window} if window and repeat else {}
    held = [f for f in loud if repeats(f, repeat) and finding_key(f) in paged] if paged else []
    loud = [f for f in loud if f not in held]
    soft = soft + held
    if mode == "page":
        note = "" if delivered else "; the findings could NOT be written to Loki, so read journalctl -u vault-audit-watch on metrics-240"
        for group, send, tier in ((loud, post_fn, "page"), (soft, digest_fn or post_fn, "digest")):
            if not group:
                continue
            HUB_KEY["key"] = "vault-audit-watch:" + tier + ":" + hashlib.sha256("\n".join(sorted(
                "%s|%s|%s|%s|%s|%s" % (f.get("rule"), f.get("caller", ""), f.get("op", ""), f.get("path", ""), f.get("addr", ""), f.get("scope_id", ""))
                for f in group)).encode()).hexdigest()[:16]
            if tier == "page" and window and repeat:
                # The hub drops a repeated key for six hours and answers 200, so a renewed page after the
                # window needs a new key. One window number per page keeps a retry on the same key.
                HUB_KEY["key"] += ":w%d" % int(now // window)
            delivered = send(dm_text(group, summary + note)) and delivered
        if window and repeat and delivered:
            for f in loud:
                if repeats(f, repeat):
                    paged[finding_key(f)] = now
        new["paged"] = dict(sorted(paged.items(), key=lambda kv: kv[1])[-PAGED_MAX:])
    if findings and not delivered:
        # Keep the cursor and the seen set, so the same lines are judged and reported again.
        # Pin the cursor on a first run too, or the first window would slide past these lines.
        # Exit code 3 fails the unit: a pinned cursor behind a green unit would hide every later write.
        return 3, summary + "; delivery FAILED, the window stays unread", findings, dict(state, read_failures=0, read_paged=False, cursor_ns=cursor)
    return (1 if loud else 0), summary, findings, new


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
    code, summary, findings, new = run(rules, state, time.time(), rules.get("mode") or "observe", commit=not check, digest_fn=post_digest)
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
