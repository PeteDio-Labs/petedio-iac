#!/usr/bin/env python3
"""secrets-register.py: check secrets/register.yml against the code and against Vault (PET-685).

The register lists every secret's owner, rotation method and expiry rule. It holds no values.
This script joins it with two other sources of truth:

  code   every `kv/...` path that scripts/, ansible/, environments/, modules/ and .github/
         name outside a comment, and outside vault-config (which holds grants, not reads)
  vault  (live mode) each path's KV metadata: `updated_time` and the current version

It fails (exit 1) when:
  - code reads a path that has no register entry, which means no owner
  - a register entry names a path that no code reads and that lists no `consumers_external`
  - (live) an entry's path is absent from Vault and the entry is not `optional`
  - (live) an entry expires within WARN_DAYS, or has already expired

An expiry never fails the offline run, which is the pull request check. A pull request cannot
renew a credential, so a date that comes due would turn every pull request red until a person
rotates the secret (2026-12-10, the claude-ops token). Offline, a due entry prints `WARN` and
an Actions warning. The nightly live run owns expiry: it fails, and it prints one `ALERT` line
on the days in ALERT_DAYS and on each day from DAILY_UNDER down, which the workflow sends as
the DM. Other days print `ALERT-NONE`, so a due date sends a few messages, not one a night.

It exits 2, never 0, when the examination itself was incomplete: no register entries, too few
code files, or a Vault read that failed for any reason other than "absent". The last line says
what was examined, so "0 problems" cannot hide "0 examined".

Usage:
  scripts/secrets-register.py                 offline: register against code
  scripts/secrets-register.py --live          also read Vault KV metadata (nightly job)
  scripts/secrets-register.py --report [FILE] write the generated register as Markdown (stdout by default)
  scripts/secrets-register.py --self-test     prove an entry that expires in 7 days is caught

`--report` joins the register with the Vault policies in vault-config (which role can read each
path), the code that reads it, and, in live mode, the last write time. It runs the same checks
first and exits non-zero when they fail, so a report never hides a failing register.

Live mode reads $VAULT_ADDR and $VAULT_TOKEN, and trusts $VAULT_CACERT when it is set. It
reads metadata only, never a secret value.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:  # fail closed: a checker that cannot read its register checks nothing
    print("secrets-register: PyYAML is not installed, so nothing was examined.", file=sys.stderr)
    sys.exit(2)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REGISTER = os.environ.get("SECRETS_REGISTER") or os.path.join(REPO_ROOT, "secrets", "register.yml")
SCAN_DIRS = ["scripts", "ansible", "environments", "modules", ".github"]
# vault-config holds policy grants and auth roles. A grant names a path, but it reads nothing.
SKIP_PREFIXES = ("environments/homelab/vault-config/",)
# callers-version-watch.ts lists kv/callers metadata (names and created times) and never reads a value,
# so its path strings name no secret (CHG-0017, #1027 turned main red without this).
SKIP_FILES = {"scripts/secrets-register.py", "scripts/callers-version-watch.ts"}
SKIP_SUFFIXES = (".lock", ".png", ".crt", ".pem", ".md", ".test.ts")
WARN_DAYS = 30
# The nightly run alerts when an entry has exactly this many days left, and on every day once
# DAILY_UNDER or fewer remain. A run missed on one of these days is covered by the next one.
ALERT_DAYS = (30, 14, 7)
DAILY_UNDER = 3
ALERT_MAX = 900
# Vault answers 429 under its rate limit quota, and the nightly run reads about 100 paths.
RETRY_CODES = (429, 500, 502, 503, 504)
RETRY_WAITS = (2, 5, 10, 20)
# A host picks a re-issued token up at its daily timer run. Two days without a renewal of the
# successor means the pickup failed.
PICKUP_DAYS = 2
READ_GAP = 0.15
MIN_FILES = 40
MIN_ENTRIES = 10

# A reference runs to the first character a Vault path cannot hold. Template characters end it,
# and mark the reference as dynamic: only its prefix is known.
REF = re.compile(r"kv/(?:data/|metadata/)?([A-Za-z0-9_-]+(?:/[A-Za-z0-9_.*<$-]+)*)")
DYNAMIC = re.compile(r"[*<$]")


def is_comment(line: str) -> bool:
    s = line.lstrip()
    return s.startswith("#") or s.startswith("//")


def scan_code() -> tuple[dict[str, set[str]], int]:
    """Return {reference: {files}} and the number of files read."""
    refs: dict[str, set[str]] = {}
    nfiles = 0
    for top in SCAN_DIRS:
        base = os.path.join(REPO_ROOT, top)
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in (".terraform", "node_modules", ".git")]
            for name in files:
                rel = os.path.relpath(os.path.join(root, name), REPO_ROOT)
                if rel.startswith(SKIP_PREFIXES) or rel in SKIP_FILES or rel.endswith(SKIP_SUFFIXES):
                    continue
                try:
                    with open(os.path.join(root, name), encoding="utf-8") as fh:
                        lines = fh.read().splitlines()
                except (UnicodeDecodeError, OSError):
                    continue
                nfiles += 1
                for line in lines:
                    if is_comment(line):
                        continue
                    for m in REF.finditer(line):
                        ref = "kv/" + m.group(1).rstrip(".")
                        # A mount or a bare directory ("kv/services/") names no secret.
                        if ref.count("/") < 2 or ref.endswith("/"):
                            continue
                        refs.setdefault(ref, set()).add(rel)
    return refs, nfiles


def covers(entry_path: str, ref: str) -> bool:
    """True when an entry's path (a glob, or a path with a field suffix) accounts for ref."""
    m = DYNAMIC.search(ref)
    if m:
        prefix = ref[: m.start()]
        return entry_path.startswith(prefix) or fnmatch.fnmatch(prefix, entry_path.rstrip("/") + "*")
    # Nested KV paths are distinct secrets, not fields of their parent, so match exactly.
    return fnmatch.fnmatch(ref, entry_path)


POLICY_BLOCK = re.compile(r'resource\s+"vault_policy"\s+"[^"]+"\s*\{(.*?)\n\}', re.S)
POLICY_NAME = re.compile(r'name\s*=\s*"([^"]+)"')
POLICY_PATH = re.compile(r'path\s+"kv/data/([^"]+)"\s*\{[^}]*?capabilities\s*=\s*\[([^\]]*)\]', re.S)


def scan_policies() -> tuple[list[tuple[str, str, str]], int]:
    """Return [(policy, glob, capabilities)] for each kv/data grant in vault-config, and the policy count."""
    grants: list[tuple[str, str, str]] = []
    npol = 0
    path = os.path.join(REPO_ROOT, "environments", "homelab", "vault-config", "policies.tf")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for block in POLICY_BLOCK.findall(text):
        name = POLICY_NAME.search(block)
        if not name:
            continue
        npol += 1
        for glob, caps in POLICY_PATH.findall(block):
            caps = ",".join(c.strip().strip('"') for c in caps.split(",") if c.strip())
            grants.append((name.group(1), "kv/" + glob, caps))
    return grants, npol


def load_register(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict) or not isinstance(doc.get("secrets"), list):
        raise SystemExit("secrets-register: register.yml has no `secrets:` list.")
    return doc["secrets"]


def expiry_error(entry: dict) -> str | None:
    """Return why an `expiry` declaration is malformed, or None when it is valid."""
    rule = entry.get("expiry")
    if not isinstance(rule, dict) or "rule" not in rule:
        return "`expiry` must be a mapping with a `rule` (none, date, ttl_days or metadata_expires_at)"
    kind = rule["rule"]
    if kind in ("none", "metadata_expires_at"):
        return None
    if kind == "date":
        d = rule.get("date")
        if isinstance(d, dt.datetime) or not isinstance(d, dt.date):
            return "`expiry.date` must be an unquoted YYYY-MM-DD date"
        return None
    if kind == "ttl_days":
        days = rule.get("days")
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            return "`expiry.days` must be a positive integer"
        return None
    return f"unknown expiry rule {kind!r}"


def tracked_error(entry: dict) -> str | None:
    """A `kind: tracked` entry is a key the lab cannot mint (a Plane PAT, the Anthropic key, a
    GitHub App key, the Discord bot token). The register holds only metadata for it, so the entry
    must name where to rotate it and a real expiry date, or the nightly warning has nothing to count."""
    where = entry.get("rotate_at")
    if not (isinstance(where, str) and where.strip()):
        return "a `tracked` entry needs `rotate_at`: the page or command where its owner rotates it"
    if where.strip().lower().startswith("unrecorded"):
        return "`rotate_at` of a `tracked` entry cannot be `unrecorded`"
    rule = entry.get("expiry")
    if not isinstance(rule, dict) or rule.get("rule") != "date":
        return "a `tracked` entry needs `expiry: {rule: date, date: YYYY-MM-DD}`, because the lab cannot read the expiry itself"
    return None


def expiry_of(entry: dict, updated: dt.datetime | None,
              expires: dt.date | None = None) -> tuple[dt.date | None, str]:
    rule = entry.get("expiry") or {}
    kind = rule.get("rule")
    if kind in (None, "none"):
        return None, "no expiry"
    if kind == "date":
        d = rule.get("date")
        if isinstance(d, dt.datetime):
            d = d.date()
        if not isinstance(d, dt.date):
            return None, "bad date"
        return d, f"fixed date {d}"
    if kind == "ttl_days":
        days = int(rule.get("days", 0))
        if updated is None:
            return None, "ttl_days needs live mode"
        return (updated + dt.timedelta(days=days)).date(), f"{days} days after {updated.date()}"
    if kind == "metadata_expires_at":
        # The real expiry, which the writer records in the path's custom metadata. keys.py writes
        # Cloudflare's expires_at there, and a rotate keeps it (PET-904).
        if expires is None:
            return None, "metadata_expires_at needs live mode"
        return expires, f"expires_at in custom metadata"
    return None, f"unknown rule {kind!r}"


def check(entries: list[dict], refs: dict[str, set[str]], today: dt.date,
          metadata: dict[str, dict | None] | None) -> tuple[list[str], list[dict]]:
    """Return (problems, due). A problem is a defect in the register, the code or Vault. A due
    item is an entry inside WARN_DAYS of its expiry, or past it: {path, left, when, why, rotation}."""
    problems: list[str] = []
    due: list[dict] = []
    seen: set[str] = set()
    for e in entries:
        for field in ("path", "owner", "rotation", "expiry"):
            if field not in e:
                problems.append(f"entry {e.get('path', e)!r} has no `{field}`")
        for field in ("path", "owner", "rotation"):
            v = e.get(field)
            if field in e and not (isinstance(v, str) and v.strip()):
                problems.append(f"entry {e.get('path', e)!r}: `{field}` must be a non-empty string")
        p = e.get("path", "")
        if p in seen:
            problems.append(f"{p}: listed twice")
        seen.add(p)
        if "*" in p and e.get("kind") != "external":
            problems.append(f"{p}: a wildcard path checks no concrete secret, so list each path")
        heir = e.get("superseded_by")
        if heir is not None and not any(o.get("path") == heir and o is not e for o in entries):
            problems.append(f"{p}: `superseded_by` names {heir!r}, which is not another entry's path")
        bad = expiry_error(e) if "expiry" in e else None
        if bad:
            problems.append(f"{p}: {bad}")
        if e.get("kind") == "tracked":
            bad = tracked_error(e)
            if bad:
                problems.append(f"{p}: {bad}")
        for f in e.get("fields") or []:
            fname = f.get("name") if isinstance(f, dict) else None
            if not (isinstance(fname, str) and fname.strip()
                    and isinstance(f.get("rotation"), str) and f["rotation"].strip()
                    and not expiry_error(f)):
                problems.append(f"{p}: each `fields` item needs a `name`, a `rotation` and a valid `expiry`")

    # Code that reads a path no entry accounts for.
    for ref, files in sorted(refs.items()):
        if not any(covers(e.get("path", "\0"), ref) for e in entries):
            problems.append(f"{ref}: read by {sorted(files)[0]}"
                            f"{' and %d more' % (len(files) - 1) if len(files) > 1 else ''}, but has no owner in the register")

    for e in entries:
        p = e.get("path", "")
        if e.get("kind") == "external" or e.get("status") == "retired":
            consumed = True
        else:
            consumed = any(covers(p, r) for r in refs) or bool(e.get("consumers_external"))
        if not consumed:
            problems.append(f"{p}: no code reads it and the entry names no `consumers_external`")

        updated = expires = None
        meta = (metadata or {}).get(p)
        if metadata is not None and e.get("kind") != "external" and e.get("status") != "retired":
            if meta is None:
                if not e.get("optional"):
                    problems.append(f"{p}: absent from Vault (mark it `optional: true` if it is not seeded yet)")
            else:
                updated, expires = meta["updated"], meta.get("expires")
                if (e.get("expiry") or {}).get("rule") == "metadata_expires_at" and expires is None:
                    problems.append(f"{p}: no valid expires_at in its custom metadata, so its expiry is unknown")
        when, why = expiry_of(e, updated, expires)
        # `superseded_by` names a path that holds this entry's successor token. Its recorded
        # expiry replaces this entry's typed date only once Vault shows the successor in use: a
        # token in the path proves a re-issue ran, not that the host installed it. Until then the
        # typed date keeps counting, and a successor nobody picked up in two days is a problem.
        # Live only: offline cannot see Vault, and offline only warns.
        heir = e.get("superseded_by")
        heir_meta = metadata.get(heir) if heir and metadata is not None else None
        if heir_meta is not None:
            if heir_meta.get("adopted") is True:
                when = None
            else:
                # A later re-issue waits for pickup. When Vault shows an earlier re-issued token
                # in use, that token's recorded expiry is the one that counts. With no token
                # confirmed in use, the typed date counts: nothing here guesses.
                if heir_meta.get("installed_expires"):
                    when, why = heir_meta["installed_expires"], f"the token in use, from an earlier re-issue than the one waiting in {heir}"
                # The wait runs from the oldest re-issue nobody picked up, so a retry does not reset it.
                waited = (today - (heir_meta.get("waiting_since") or heir_meta["updated"].date())).days
                if waited >= PICKUP_DAYS:
                    problems.append(f"{p}: {heir} has held a re-issued token for {waited} days, and Vault shows "
                                    f"no renewal of it ({heir_meta.get('adopted_why') or 'no reason recorded'}). "
                                    "The host has not picked it up, so the old expiry still counts")
        if when is not None:
            left = (when - today).days
            if left <= WARN_DAYS:
                due.append({"path": p, "left": left, "when": when, "why": why,
                            "rotation": str(e.get("rotation", "")).strip()})
    return problems, due


def due_text(d: dict) -> str:
    if d["left"] < 0:
        return f"{d['path']}: expired {-d['left']} days ago ({d['why']})"
    return f"{d['path']}: expires in {d['left']} days ({d['why']})"


def alerts_today(due: list[dict]) -> list[dict]:
    """The due items that send a message today."""
    return [d for d in due if d["left"] <= DAILY_UNDER or d["left"] in ALERT_DAYS]


def alert_line(problems: list[str], due: list[dict]) -> str:
    """One `ALERT <text>` line for the workflow to send, or `ALERT-NONE <reason>`."""
    parts = [f"{due_text(d)}. To renew: {d['rotation'] or 'no rotation recorded'}"
             for d in sorted(alerts_today(due), key=lambda d: d["left"])]
    if problems:
        parts.append(f"{len(problems)} register problem(s), first: {problems[0]}")
    if not parts:
        waiting = sorted(d["left"] for d in due)
        return (f"ALERT-NONE {len(due)} entries are due, the nearest in {waiting[0]} days; "
                f"the next message goes at {', '.join(map(str, ALERT_DAYS))} days or under {DAILY_UNDER + 1}"
                if waiting else "ALERT-NONE nothing is due and nothing failed")
    text = " | ".join(" ".join(p.split()) for p in parts)
    if len(text) > ALERT_MAX:
        text = text[:ALERT_MAX - 20].rstrip() + " ... (cut; see the run)"
    return "ALERT Secrets register: " + text


def vault_get(req: urllib.request.Request, ctx: ssl.SSLContext, sleep=time.sleep,
              opener=urllib.request.urlopen) -> dict:
    """GET with retries on a rate limit or a server error. Raises the last error."""
    for wait in (*RETRY_WAITS, None):
        try:
            with opener(req, context=ctx, timeout=15) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if err.code not in RETRY_CODES or wait is None:
                raise
            sleep(wait)
    raise RuntimeError("unreachable")


def token_in_use(addr: str, token: str, ctx: ssl.SSLContext, accessor: str, get=None) -> tuple[bool, str]:
    """Whether Vault shows a renewal of the token behind an accessor, and why not.

    The re-issue run never renews the token it mints. Only the host's renew script does, right
    after it installs the token, so a renewal time is proof of the install. Any failed lookup is
    "not in use": the caller then keeps the old expiry counting, which is the safe direction.
    """
    req = urllib.request.Request(f"{addr}/v1/auth/token/lookup-accessor", method="POST",
                                 data=json.dumps({"accessor": accessor}).encode(),
                                 headers={"X-Vault-Token": token, "Content-Type": "application/json"})
    try:
        data = (get or vault_get)(req, ctx)["data"]
    except urllib.error.HTTPError as err:
        return False, f"the accessor lookup answered {err.code}"
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as err:
        return False, f"the accessor lookup failed: {err}"
    if data.get("last_renewal_time"):
        return True, ""
    return False, "the token was never renewed"


def vault_time(text: str) -> dt.datetime:
    """A Vault RFC 3339 time, with nanoseconds and with Z or a numeric offset."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", str(text))
    if not m:
        raise ValueError(f"unparseable time {text!r}")
    return dt.datetime.fromisoformat(m.group(1) + (m.group(2) or "")[:7] + ("+00:00" if m.group(3) == "Z" else m.group(3)))


def handoff_state(custom: dict, in_use) -> dict:
    """Which re-issued token a host holds, from a handoff path's custom metadata.

    The re-issue run records the current token as token_accessor, expires_at and minted_at, and
    the two before it as prior_1 and prior_2 ("accessor expires_at minted_at"). `in_use` asks
    Vault about one accessor. The newest token with a renewal is the installed one. Returns
    adopted (the current token is installed), installed_expires (an earlier one is, and when it
    expires) and waiting_since (when the oldest token newer than the installed one was minted).
    """
    chain = [(custom.get("token_accessor") or "", custom.get("expires_at") or "", custom.get("minted_at") or "")]
    chain += [tuple((custom.get(k) or "").split() + ["", "", ""])[:3] for k in ("prior_1", "prior_2") if custom.get(k)]

    def day(text: str) -> dt.date | None:
        try:
            return vault_time(text).date()
        except ValueError:
            return None

    state = {"adopted": False, "adopted_why": "", "installed_expires": None, "waiting_since": None}
    for i, (accessor, expires, minted) in enumerate(chain):
        used, why_not = in_use(accessor) if accessor else (False, "no accessor was recorded")
        if used:
            if i == 0:
                state["adopted"] = True
            else:
                state["installed_expires"] = day(expires)
            break
        if i == 0:
            state["adopted_why"] = why_not
        state["waiting_since"] = day(minted) or state["waiting_since"]
    return state


def vault_metadata(entries: list[dict]) -> tuple[dict[str, dict | None], int]:
    addr = os.environ.get("VAULT_ADDR", "").rstrip("/")
    token = os.environ.get("VAULT_TOKEN", "")
    if not addr or not token:
        print("secrets-register: --live needs VAULT_ADDR and VAULT_TOKEN, so nothing was read.", file=sys.stderr)
        sys.exit(2)
    ctx = ssl.create_default_context(cafile=os.environ.get("VAULT_CACERT") or None)
    out: dict[str, dict | None] = {}
    reads = 0
    for e in entries:
        p = e.get("path", "")
        if e.get("kind") == "external" or e.get("status") == "retired" or not p.startswith("kv/"):
            continue
        req = urllib.request.Request(f"{addr}/v1/kv/metadata/{p[len('kv/'):]}",
                                     headers={"X-Vault-Token": token})
        try:
            if reads:
                time.sleep(READ_GAP)
            data = vault_get(req, ctx)["data"]
            reads += 1
            m = re.match(r"(.*?)(\.\d+)?Z$", data["updated_time"])
            if not m:
                raise ValueError(f"unparseable updated_time {data['updated_time']!r}")
            # Vault prints nanoseconds; datetime reads six digits.
            ts = m.group(1) + (m.group(2) or "")[:7] + "+00:00"
            exp = None
            raw = (data.get("custom_metadata") or {}).get("expires_at") or ""
            try:
                exp = dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).date() if raw else None
            except ValueError:
                exp = None
            out[p] = {"updated": dt.datetime.fromisoformat(ts), "version": data["current_version"],
                      "expires": exp}
            accessor = (data.get("custom_metadata") or {}).get("token_accessor") or ""
            if accessor:
                out[p].update(handoff_state(data.get("custom_metadata") or {},
                                            lambda acc: token_in_use(addr, token, ctx, acc)))
        except urllib.error.HTTPError as err:
            if err.code == 404:
                reads += 1
                out[p] = None
            else:
                print(f"secrets-register: Vault answered {err.code} for {p}"
                      f"{' after %d tries' % (len(RETRY_WAITS) + 1) if err.code in RETRY_CODES else ''}"
                      f", so the read is incomplete ({reads} paths read before it).", file=sys.stderr)
                sys.exit(2)
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as err:
            print(f"secrets-register: could not read {p}: {err}", file=sys.stderr)
            sys.exit(2)
    return out, reads


def consumers_of(path: str, refs: dict[str, set[str]]) -> list[str]:
    return sorted({f for r, files in refs.items() if covers(path, r) for f in files})


def render_report(entries: list[dict], refs: dict[str, set[str]], grants: list[tuple[str, str, str]],
                  metadata: dict[str, dict | None] | None, today: dt.date) -> str:
    """Render the register as Markdown. It carries paths, owners and dates, never a value."""
    def cell(v: str) -> str:
        return v.replace("|", "\\|").replace("\n", " ")

    live = metadata is not None
    out = [
        "# Generated secrets register",
        "",
        f"Generated {today} by `scripts/secrets-register.py --report` from `secrets/register.yml`, the",
        "`kv/...` references in the code and the Vault policies in `vault-config/policies.tf`. "
        + ("Last write times come from Vault KV metadata." if live
           else "Offline: last write times need `--live`, so they read `unknown`."),
        "It holds no secret values.",
        "",
        "| Vault path | Owner | Read by (Vault roles) | Consumers (code) | Rotation | Last write | Expiry |",
        "|---|---|---|---|---|---|---|",
    ]
    for e in entries:
        p = e.get("path", "")
        roles = sorted({f"{pol} ({caps})" for pol, glob, caps in grants if fnmatch.fnmatch(p, glob)})
        cons = consumers_of(p, refs)
        ext = e.get("consumers_external")
        consumer = ", ".join(f"`{c}`" for c in cons[:4]) + (f" +{len(cons) - 4} more" if len(cons) > 4 else "")
        if ext:
            consumer = (consumer + "; " if consumer else "") + str(ext)
        meta = (metadata or {}).get(p)
        if meta is not None:
            last = str(meta["updated"].date())
        elif e.get("rotated"):
            last = str(e["rotated"])
        else:
            last = "unknown" if not live else ("absent" if e.get("kind") != "external" else "unknown")
        when, why = expiry_of(e, meta["updated"] if meta else None, meta.get("expires") if meta else None)
        expiry = str(when) if when else "none"
        out.append("| " + " | ".join(cell(x) for x in (
            f"`{p}`", e.get("owner", ""), "; ".join(roles) or "none", consumer or "none",
            e.get("rotation", ""), last, expiry)) + " |")
        for f in e.get("fields") or []:
            fw, _ = expiry_of(f, None)
            out.append("| " + " | ".join(cell(x) for x in (
                f"&nbsp;&nbsp;↳ field `{f.get('name', '')}`", f.get("owner", e.get("owner", "")),
                "", f.get("consumer", ""), f.get("rotation", ""), "",
                str(fw) if fw else "none")) + " |")
    out += ["", f"{len(entries)} entries, {len(grants)} policy grants read."]
    return "\n".join(out) + "\n"


def self_test() -> int:
    """An entry that expires in 7 days must be due and must not be a problem. One that expires
    in 60 days must be neither. The alert must go on its days and stay quiet between them."""
    today = dt.date(2026, 1, 1)
    refs = {"kv/services/probe": {"scripts/x.sh"}}
    base = {"path": "kv/services/probe", "owner": "pedro", "rotation": "manual"}

    def probs(*a):
        return check(*a)[0]

    def dues(*a):
        return check(*a)[1]

    def at(days):
        return dict(base, expiry={"rule": "date", "date": today + dt.timedelta(days=days)})

    soon, later = at(7), at(60)
    soon_due, soon_bad = dues([soon], refs, today, None), probs([soon], refs, today, None)
    good = check([later], refs, today, None)
    past = dues([at(-2)], refs, today, None)
    tr = dict(at(40), kind="tracked", rotate_at="https://console.anthropic.com/settings/keys")
    tr_ok = check([tr], refs, today, None)
    tr_no_where = probs([{k: v for k, v in tr.items() if k != "rotate_at"}], refs, today, None)
    tr_unrec = probs([dict(tr, rotate_at="unrecorded: no seed script names it")], refs, today, None)
    tr_no_date = probs([dict(tr, expiry={"rule": "none"})], refs, today, None)
    tr_due = dues([dict(tr, expiry={"rule": "date", "date": today + dt.timedelta(days=14)})], refs, today, None)
    orphan = probs([later], {**refs, "kv/services/other": {"scripts/y.sh"}}, today, None)
    # A quoted date, an unknown rule and an empty mapping must fail, not pass as "no expiry".
    quoted = probs([dict(base, expiry={"rule": "date", "date": "2027-01-01"})], refs, today, None)
    unknown = probs([dict(base, expiry={"rule": "weekly"})], refs, today, None)
    empty = probs([dict(base, expiry={})], refs, today, None)
    # A retired entry whose path is gone from Vault is correct; a live one is not.
    gone = {"kv/services/probe": None}
    retired = probs([dict(later, status="retired")], refs, today, gone)
    live_gone = probs([later], refs, today, gone)
    blank = probs([dict(later, owner=None, rotation="  ")], refs, today, None)
    child = probs([later], {**refs, "kv/services/probe/child": {"scripts/z.sh"}}, today, None)
    wild = probs([dict(later, path="kv/services/probe-*")], refs, today, None)
    badfield = probs([dict(later, fields=[{"name": "k"}])], refs, today, None)
    # metadata_expires_at reads the recorded expiry, not the last write: a token rotated
    # yesterday that expires in 5 days must still be due, and a missing expiry must fail.
    md = dict(base, expiry={"rule": "metadata_expires_at"})
    fresh = dt.datetime(2025, 12, 31, tzinfo=dt.timezone.utc)
    md_soon = dues([md], refs, today, {"kv/services/probe": {"updated": fresh, "version": 2,
                                                             "expires": today + dt.timedelta(days=5)}})
    md_none = probs([md], refs, today, {"kv/services/probe": {"updated": fresh, "version": 2, "expires": None}})
    report = render_report([dict(later, fields=[{"name": "k", "rotation": "manual", "expiry": {"rule": "none"}}])],
                           refs, [("pol", "kv/services/probe", "read")], None, today)
    # The alert goes at 30, 14 and 7 days, daily from 3 days down and after expiry, and for any
    # problem. Between those days a due entry sends nothing.
    sends = {d: alert_line([], dues([at(d)], refs, today, None)).startswith("ALERT ")
             for d in (31, 30, 29, 15, 14, 13, 7, 4, 3, 2, 0, -5)}
    want = {31: False, 30: True, 29: False, 15: False, 14: True, 13: False, 7: True, 4: False,
            3: True, 2: True, 0: True, -5: True}
    problem_alert = alert_line(["x: absent from Vault"], [])
    long_alert = alert_line(["p" * 5000], [])
    # A rate limit is retried, and an error that outlasts the retries is raised.
    waits: list[int] = []

    def flaky(fails):
        calls = {"n": 0}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return b'{"data": {"ok": 1}}'

        def opener(req, context=None, timeout=None):
            calls["n"] += 1
            if calls["n"] <= fails:
                raise urllib.error.HTTPError("u", 429, "limited", None, None)
            return Resp()
        return opener

    retried = vault_get(None, None, sleep=waits.append, opener=flaky(2)) == {"data": {"ok": 1}}
    try:
        vault_get(None, None, sleep=waits.append, opener=flaky(99))
        gave_up = False
    except urllib.error.HTTPError:
        gave_up = True
    # main(): offline, due entries exit 0 and a malformed one exits 1. The register is this
    # repository's own, so the floor and the code scan are real. Every entry's expiry is first
    # set to none: the test must not depend on what is due in the real register on the day it
    # runs, or a real expiry would fail this self-test and turn every pull request red again.
    import copy
    import subprocess
    import tempfile
    exits = {}
    with open(REGISTER, encoding="utf-8") as fh:
        real = yaml.safe_load(fh)
    for e in real["secrets"]:
        # A tracked entry must carry a date (tracked_error), so it gets one far enough out to never be due.
        e["expiry"] = ({"rule": "date", "date": dt.date.today() + dt.timedelta(days=3650)}
                       if e.get("kind") == "tracked" else {"rule": "none"})
        e.pop("superseded_by", None)
    soon_rule = {"rule": "date", "date": dt.date.today() + dt.timedelta(days=5)}
    for name, edits in (("none due", {}), ("two due", {0: soon_rule, 1: {"rule": "date", "date": dt.date.today() - dt.timedelta(days=2)}}),
                        ("malformed and one due", {0: {"rule": "weekly"}, 1: soon_rule})):
        doc = copy.deepcopy(real)
        for i, rule in edits.items():
            doc["secrets"][i]["expiry"] = rule
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as tmp:
            yaml.safe_dump(doc, tmp)
        run = subprocess.run([sys.executable, os.path.abspath(__file__)], capture_output=True, text=True,
                             env={**os.environ, "SECRETS_REGISTER": tmp.name, "GITHUB_ACTIONS": ""})
        os.unlink(tmp.name)
        lines = run.stdout.splitlines()
        exits[name] = (run.returncode, sum(ln.startswith("WARN") for ln in lines),
                       sum(ln.startswith("FAIL") for ln in lines), sum(ln.startswith("ALERT") for ln in lines))
    # superseded_by: live, the typed date stops counting once the named path exists in Vault.
    ext = dict(at(5), path="token:probe", kind="external", superseded_by="kv/services/probe")
    heir_entry = dict(base, expiry={"rule": "metadata_expires_at"}, optional=True)
    def far(adopted, age):
        return {"kv/services/probe": {"updated": dt.datetime.combine(today - dt.timedelta(days=age), dt.time(), dt.timezone.utc),
                                      "version": 1, "expires": today + dt.timedelta(days=80),
                                      "adopted": adopted, "adopted_why": "" if adopted else "the token was never renewed"}}
    sup_absent = [d["path"] for d in dues([ext, heir_entry], refs, today, {"kv/services/probe": None})]
    sup_present = [d["path"] for d in dues([ext, heir_entry], refs, today, far(True, 3))]
    # Written but not picked up: the old expiry still counts, and after two days it is a problem.
    sup_fresh = (dues([ext, heir_entry], refs, today, far(False, 0)), probs([ext, heir_entry], refs, today, far(False, 0)))
    sup_stuck = (dues([ext, heir_entry], refs, today, far(False, 2)), probs([ext, heir_entry], refs, today, far(False, 2)))
    sup_wait_ok = ([d["path"] for d in sup_fresh[0]] == ["token:probe"] and not sup_fresh[1]
                   and [d["path"] for d in sup_stuck[0]] == ["token:probe"]
                   and any("has not picked it up" in p for p in sup_stuck[1]))
    used = token_in_use("http://v", "t", None, "acc", get=lambda r, c: {"data": {"last_renewal_time": 1797005988}})
    unused = token_in_use("http://v", "t", None, "acc", get=lambda r, c: {"data": {"last_renewal_time": None}})
    def refuse(r, c):
        raise urllib.error.HTTPError("u", 403, "denied", {}, None)
    denied = token_in_use("http://v", "t", None, "acc", get=refuse)
    # Re-issues A, B and C, newest C. The host holds A; B and C were never picked up. A's expiry
    # counts (not B's), and the wait runs from B, so re-issuing C does not reset it.
    custom = {"token_accessor": "C", "expires_at": "2027-03-10T10:00:00Z", "minted_at": "2026-12-10T10:00:00Z",
              "prior_1": "B 2027-03-08T10:00:00Z 2026-12-08T10:00:00-05:00",
              "prior_2": "A 2026-12-12T10:00:00Z 2026-09-13T10:00:00Z"}
    def only(*names):
        return lambda acc: (True, "") if acc in names else (False, "the token was never renewed")
    st_a = handoff_state(custom, only("A"))
    st_none = handoff_state(custom, only())
    st_c = handoff_state(custom, only("C", "A"))
    chain_ok = (st_a == {"adopted": False, "adopted_why": "the token was never renewed",
                         "installed_expires": dt.date(2026, 12, 12), "waiting_since": dt.date(2026, 12, 8)}
                and st_none["installed_expires"] is None and st_none["waiting_since"] == dt.date(2026, 9, 13)
                and st_c["adopted"] is True and st_c["installed_expires"] is None)
    day0 = dt.date(2026, 12, 11)
    two = {"kv/services/probe": {"updated": dt.datetime(2026, 12, 10, 10, tzinfo=dt.timezone.utc), "version": 3,
                                 "expires": dt.date(2027, 3, 10), **st_a}}
    sup_second = [(d["path"], d["left"]) for d in dues([dict(ext, expiry={"rule": "none"}), heir_entry], refs, day0, two)]
    sup_second_bad = probs([dict(ext, expiry={"rule": "none"}), heir_entry], refs, day0, two)
    sup_wait_ok = (sup_wait_ok and chain_ok and sup_second == [("token:probe", 1)]
                   and any("for 3 days" in p for p in sup_second_bad))
    sup_wait_ok = sup_wait_ok and used == (True, "") and unused[0] is False and denied[0] is False and "403" in denied[1]
    sup_offline = [d["path"] for d in dues([ext, heir_entry], refs, today, None)]
    sup_bad = probs([dict(ext, superseded_by="kv/services/nope"), heir_entry], refs, today, None)
    sup_ok = (sup_wait_ok and sup_absent == ["token:probe"] and sup_present == [] and sup_offline == ["token:probe"]
              and any("superseded_by" in p for p in sup_bad))
    main_ok = sup_ok and exits == {"none due": (0, 0, 0, 0), "two due": (0, 2, 0, 0), "malformed and one due": (1, 1, 1, 0)}
    ok = (main_ok and len(soon_due) == 1 and soon_due[0]["left"] == 7 and not soon_bad
          and good == ([], []) and len(past) == 1 and past[0]["left"] == -2
          and bool(badfield) and "pol (read)" in report and "field `k`" in report
          and any("no owner" in p for p in orphan)
          and tr_ok == ([], []) and any("rotate_at" in p for p in tr_no_where) and any("unrecorded" in p for p in tr_unrec)
          and any("expiry" in p for p in tr_no_date) and len(tr_due) == 1 and tr_due[0]["left"] == 14
          and quoted and unknown and empty and not retired and live_gone
          and len(md_soon) == 1 and md_soon[0]["left"] == 5 and any("expiry is unknown" in p for p in md_none)
          and any("wildcard" in p for p in wild)
          and len(blank) >= 2 and any("no owner" in p for p in child)
          and sends == want and problem_alert.startswith("ALERT ") and "absent" in problem_alert
          and len(long_alert) <= ALERT_MAX + 40 and "\n" not in long_alert
          and alert_line([], []).startswith("ALERT-NONE ")
          and retried and gave_up and waits[:2] == list(RETRY_WAITS[:2]))
    print(f"self-test: tracked entry ok -> {tr_ok == ([], [])}; no rotate_at / unrecorded / no date refused -> "
          f"{bool(tr_no_where and tr_unrec and tr_no_date)}; due in 14 days -> {[due_text(d) for d in tr_due]}")
    print(f"self-test: quoted date / unknown rule / empty expiry -> {bool(quoted and unknown and empty)}")
    print(f"self-test: metadata expiry in 5 days -> {[due_text(d) for d in md_soon]}; missing -> {md_none}")
    print(f"self-test: retired 404 passes -> {not retired}; live 404 fails -> {bool(live_gone)}")
    print(f"self-test: 7-day entry -> due {[due_text(d) for d in soon_due] or 'NOT DUE (wrong)'}, problems {soon_bad or 'none'}")
    print(f"self-test: 60-day entry -> {good if good != ([], []) else 'not due, no problems'}")
    print(f"self-test: expired entry -> {[due_text(d) for d in past] or 'NOT DUE (wrong)'}")
    print(f"self-test: alert days (days left -> sends) -> {sends}{'' if sends == want else ' WRONG, want %s' % want}")
    print(f"self-test: 429 twice then ok -> {retried}; 429 forever raises -> {gave_up}; waits {waits[:2]}")
    print(f"self-test: unowned path -> {orphan or 'NO PROBLEM (wrong)'}")
    print(f"self-test: superseded_by -> path absent: due {sup_absent}; in use: due {sup_present}; written but unused: due {[d['path'] for d in sup_fresh[0]]}, after 2 days {sup_stuck[1]}; lookup refused -> {denied}; two re-issues waiting while the host holds a third: {st_a}, due {sup_second}; offline: due {sup_offline}; bad name fails {bool(sup_bad)}")
    print(f"self-test: offline main() (exit, WARN lines, FAIL lines, ALERT lines) -> {exits}{'' if main_ok else ' WRONG'}")
    print("self-test: " + ("passed" if ok else "FAILED"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live", action="store_true", help="also read Vault KV metadata")
    ap.add_argument("--report", nargs="?", const="-", metavar="FILE",
                    help="write the generated register as Markdown (- for stdout)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for tests")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    entries = load_register(REGISTER)
    refs, nfiles = scan_code()
    metadata, reads = (vault_metadata(entries) if args.live else (None, 0))

    problems, due = check(entries, refs, today, metadata)
    out = sys.stderr if args.report == "-" else sys.stdout
    for p in problems:
        print(f"FAIL {p}", file=out)
    for d in due:
        # Live, a due entry fails the nightly run. Offline it warns: a pull request cannot renew
        # a credential, so it must not go red on one.
        print(f"{'DUE ' if args.live else 'WARN'} {due_text(d)}", file=out)
        if not args.live and os.environ.get("GITHUB_ACTIONS") and not args.report:
            safe = due_text(d).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::warning title=secrets-register::{safe}. This does not fail the pull request. "
                  "The nightly job alerts on it.")
    grants, npol = scan_policies()
    if args.report:
        if npol < 5:
            print(f"secrets-register: read only {npol} Vault policies, so the report is incomplete.",
                  file=sys.stderr)
            return 2
        text = render_report(entries, refs, grants, metadata, today)
        if args.report == "-":
            sys.stdout.write(text)
        else:
            with open(args.report, "w", encoding="utf-8") as fh:
                fh.write(text)
    absent = sum(1 for v in (metadata or {}).values() if v is None)
    summary = (f"examined {len(entries)} register entries, {len(refs)} distinct kv references "
               f"in {nfiles} files; vault: " +
               (f"{reads} metadata reads, {absent} absent" if args.live else "not read (offline)") +
               f"; {len(problems)} problems, {len(due)} due within {WARN_DAYS} days"
               + ("" if args.live else " (due entries warn offline and fail the nightly run)"))
    summary += f"; {npol} policies, {len(grants)} grants" if args.report else ""
    print(summary, file=sys.stderr if args.report == "-" else sys.stdout)
    if len(entries) < MIN_ENTRIES or nfiles < MIN_FILES:
        print(f"secrets-register: below the floor ({MIN_ENTRIES} entries, {MIN_FILES} files), "
              "so this run examined too little to pass.", file=sys.stderr)
        return 2
    # After the floor: a run that examined too little prints no ALERT-NONE, so the workflow
    # reports it as a run that could not finish.
    if args.live and not args.report:
        print(alert_line(problems, due))
    return 1 if problems or (args.live and due) else 0


if __name__ == "__main__":
    sys.exit(main())
