#!/usr/bin/env python3
"""mcp-portal-sync.py — make the Cloudflare MCP portal read each server's tool list again.

WHY. The portal at mcp.pdlab.dev serves a stored copy of each upstream server's tools. A tool
added to the lab MCP reaches no connector until Cloudflare syncs that copy. On 2026-12-16 the
copy lacked seven tools the lab server had served for weeks, so a deploy alone is not enough.

WHAT IT DOES. For each server it sends one POST to
/accounts/<id>/access/ai-controls/mcp/servers/<server>/sync (or one GET with --mode check), then
judges the answer: the status must be `ready`, a sign-in state, when Cloudflare sends one, must be
one this script knows as good, and the tool list must not be empty. A sync must also show it happened: no error text, and
a last_successful_sync time from this run. When the POST's answer is not that fresh, the script
reads the server again a few times before it fails. With --expect lab:get_glance it also fails
when that tool is absent, so a thread can prove its tool arrived.

Runs from .github/workflows/mcp-portal-sync.yml, so its output lands in a PUBLIC run log. It
prints server ids, states, times, counts and tool names, which the repositories already publish.
Of a response it prints only these fields, cut and reduced to printable ASCII: status,
authentication_status, last_successful_sync, error and tool names. It never prints the token or
the account id.

It says what it examined: how many servers it asked and how many answered ready. A server that
could not be asked is a failure, never a skipped line, and the exit code is 1.

Usage: mcp-portal-sync.py [--mode sync|check] [--servers lab,plane,media] [--expect lab:get_glance]

Needs: VAULT_ADDR, VAULT_CACERT, VAULT_TOKEN (the deploy-mcp-portal-sync role). Standard library only.
"""
import argparse
import json
import os
import re
import ssl
import sys
import time
from datetime import datetime, timezone
import urllib.error
import urllib.request

SECRET_PATH = "kv/data/services/mcp-portal-sync"
CF_API = os.environ.get("MCP_SYNC_CF_API", "https://api.cloudflare.com/client/v4").rstrip("/")
KNOWN_SERVERS = ("lab", "plane", "media")
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
EXPECT = re.compile(r"^(lab|plane|media):[A-Za-z0-9_.-]{1,80}$")
NEEDS_ADMIN = {"required", "stale"}
SIGNED_IN = {"not_required", "connected"}
# A sync counts as this run's when its time is no older than the start less this many seconds.
SKEW = 120
POLLS = int(os.environ.get("MCP_SYNC_POLLS", "6"))
POLL_GAP = float(os.environ.get("MCP_SYNC_POLL_GAP", "10"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a token header never follows one to another host."""

    def redirect_request(self, *a, **k):
        return None
MAX_NAMES = 80


def die(msg, code=1):
    print(f"FAILED: {msg}", file=sys.stderr)
    sys.exit(code)


def vault_secret():
    for v in ("VAULT_ADDR", "VAULT_CACERT", "VAULT_TOKEN"):
        if not os.environ.get(v):
            die(f"{v} is not set, so nothing was examined.")
    ctx = ssl.create_default_context(cafile=os.environ["VAULT_CACERT"])
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(
        f"{os.environ['VAULT_ADDR']}/v1/{SECRET_PATH}",
        headers={"X-Vault-Token": os.environ["VAULT_TOKEN"]},
    )
    try:
        with opener.open(req, timeout=15) as r:
            data = json.load(r)["data"]["data"]
    except urllib.error.HTTPError as e:
        die(f"Vault answered {e.code} for {SECRET_PATH}. Run scripts/seed-mcp-portal-sync.sh, and apply vault-config/mcp-portal-sync.tf.")
    except Exception as e:  # noqa: BLE001 - report the class only, never a message that might echo a value
        die(f"Vault read failed ({type(e).__name__}).")
    if not isinstance(data, dict) or not isinstance(data.get("api_token"), str) or not data["api_token"] \
            or not re.fullmatch(r"[0-9a-f]{32}", str(data.get("account_id", ""))):
        die(f"{SECRET_PATH} lacks api_token or a 32-hex account_id.")
    return data["api_token"], str(data["account_id"])


def safe(text, limit=160):
    """A Cloudflare field, cut and reduced to printable ASCII, so it cannot write a log command."""
    return re.sub(r"[^ -~]", "?", str(text))[:limit].replace("::", ": :")


def ask(token, account, server, mode):
    """One call for one server. Returns the `result` object. Raises RuntimeError with a safe reason."""
    path = f"/accounts/{account}/access/ai-controls/mcp/servers/{server}" + ("/sync" if mode == "sync" else "")
    req = urllib.request.Request(
        f"{CF_API}{path}", method="POST" if mode == "sync" else "GET",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data=b"{}" if mode == "sync" else None,
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=90) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        hint = " The token needs Account > MCP Portals > Edit." if e.code in (401, 403) else ""
        raise RuntimeError(f"Cloudflare answered HTTP {e.code}.{hint}") from None
    except Exception as e:  # noqa: BLE001 - the class only
        raise RuntimeError(f"the call failed ({type(e).__name__})") from None
    if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("result"), dict):
        raise RuntimeError("Cloudflare answered without success and a result object")
    return body["result"]


def synced_at(result):
    """The last_successful_sync time as epoch seconds, or None when absent or unreadable."""
    raw = result.get("last_successful_sync")
    if not isinstance(raw, str):
        return None
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def fresh(result, started):
    t = synced_at(result)
    return t is not None and t >= started - SKEW


def judge(server, result, expected, started=None):
    """Return (ok, lines) for one server's result. `started` is set for a sync: epoch seconds."""
    lines, ok = [], True
    status = result.get("status")
    auth = result.get("authentication_status")
    tools = result.get("tools")
    listed = tools if isinstance(tools, list) else []
    names = sorted({t.get("name") for t in listed if isinstance(t, dict) and isinstance(t.get("name"), str)
                    and NAME.match(t["name"])})
    dropped = len(listed) - len([t for t in listed if isinstance(t, dict) and isinstance(t.get("name"), str)
                                 and NAME.match(t["name"])])
    lines.append(f"{server}: status={safe(status, 20)} sign-in={safe(auth, 20)} tools={len(names)} "
                 f"unreadable_entries={dropped} "
                 f"last_successful_sync={safe(result.get('last_successful_sync'), 40)}")
    if names:
        shown = names[:MAX_NAMES]
        lines.append(f"{server}: tools: {', '.join(shown)}" + (f" (+{len(names) - len(shown)} more)" if len(names) > len(shown) else ""))
    if status != "ready":
        ok = False
        lines.append(f"{server}: NOT READY. Cloudflare's error: {safe(result.get('error') or 'none given')}")
    if auth in NEEDS_ADMIN:
        ok = False
        lines.append(f"{server}: an administrator must sign the server in again: Zero Trust > Access controls > AI controls > "
                     "MCP servers > this server > Authenticate server. A token cannot do this step.")
    elif auth is not None and auth not in SIGNED_IN:
        # Cloudflare's answers carry no authentication_status at all (first real run, 2026-12-16),
        # so an absent field is not a verdict: status, error and the sync time judge that case.
        ok = False
        lines.append(f"{server}: sign-in state {safe(auth, 20)} is not one this script knows as good "
                     f"({', '.join(sorted(SIGNED_IN))}), so it is not a pass.")
    if started is not None:
        if result.get("error"):
            ok = False
            lines.append(f"{server}: the sync left an error: {safe(result.get('error'))}")
        if not fresh(result, started):
            ok = False
            lines.append(f"{server}: last_successful_sync is missing or older than this run, so the sync is NOT PROVED.")
    if not names:
        ok = False
        lines.append(f"{server}: the tool list is empty or unreadable, so this is not a result.")
    for tool in expected:
        if tool not in names:
            ok = False
            lines.append(f"{server}: expected tool {tool} is ABSENT in the list Cloudflare returned.")
        else:
            lines.append(f"{server}: expected tool {tool} is present.")
    return ok, lines


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("sync", "check"), default="sync")
    ap.add_argument("--servers", default=",".join(KNOWN_SERVERS))
    ap.add_argument("--expect", default="")
    a = ap.parse_args(argv)
    servers = [s for s in a.servers.split(",") if s]
    if not servers or any(s not in KNOWN_SERVERS for s in servers) or len(set(servers)) != len(servers):
        die(f"servers must be a comma list from {', '.join(KNOWN_SERVERS)}, each once.", 2)
    expects = [e for e in a.expect.split(",") if e]
    if any(not EXPECT.match(e) for e in expects):
        die("expect must look like lab:get_glance, comma separated.", 2)
    wanted = {s: [e.split(":", 1)[1] for e in expects if e.split(":", 1)[0] == s] for s in servers}
    stray = [e for e in expects if e.split(":", 1)[0] not in servers]
    if stray:
        die(f"expect names a server this run does not ask: {', '.join(stray)}.", 2)

    token, account = vault_secret()
    ready, failed = 0, 0
    for server in servers:
        try:
            started = time.time() if a.mode == "sync" else None
            try:
                result = ask(token, account, server, a.mode)
            except RuntimeError as e:
                if a.mode != "sync":
                    raise
                # Cloudflare refuses the sync of a server whose sign-in lapsed, and says why only
                # on the server's own record. Read it, so the run prints the reason. The read
                # cannot pass: its sync time is older than this run.
                print(f"{server}: the sync call failed: {str(e).rstrip('.')}.")
                try:
                    _, lines = judge(server, ask(token, account, server, "check"), wanted[server], started)
                    lines.insert(0, f"{server}: the server's stored state follows.")
                except RuntimeError as e2:
                    lines = [f"{server}: the read of its stored state failed too: {e2}"]
                for line in lines:
                    print(line)
                failed += 1
                continue
            polls = 0
            # The POST can answer before Cloudflare finishes. Read again until the sync time is
            # this run's, then judge whatever the last read holds.
            while started is not None and not fresh(result, started) and polls < POLLS:
                time.sleep(POLL_GAP)
                polls += 1
                result = ask(token, account, server, "check")
            ok, lines = judge(server, result, wanted[server], started)
            if polls:
                lines.insert(0, f"{server}: read the server {polls} more time(s) after the sync call.")
        except RuntimeError as e:
            ok, lines = False, [f"{server}: {e}"]
        for line in lines:
            print(line)
        ready, failed = ready + (1 if ok else 0), failed + (0 if ok else 1)
    print(f"{a.mode}: asked {len(servers)} server(s); ready {ready}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
