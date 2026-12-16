#!/usr/bin/env python3
"""mcp-portal-sync.py — make the Cloudflare MCP portal read each server's tool list again.

WHY. The portal at mcp.pdlab.dev serves a stored copy of each upstream server's tools. A tool
added to the lab MCP reaches no connector until Cloudflare syncs that copy. On 2026-12-16 the
copy lacked seven tools the lab server had served for weeks, so a deploy alone is not enough.

WHAT IT DOES. For each server it sends one POST to
/accounts/<id>/access/ai-controls/mcp/servers/<server>/sync (or one GET with --mode check), then
judges the answer: the status must be `ready`, the sign-in must not need an administrator, and
the tool list must not be empty. With --expect lab:get_glance it also fails when that tool is
absent, so a thread can prove its tool arrived.

Runs from .github/workflows/mcp-portal-sync.yml, so its output lands in a PUBLIC run log. It
prints server ids, states, times, counts and tool names, which the repositories already publish.
It never prints the token, the account id or a response body.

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
import urllib.error
import urllib.request

SECRET_PATH = "kv/data/services/mcp-portal-sync"
CF_API = os.environ.get("MCP_SYNC_CF_API", "https://api.cloudflare.com/client/v4").rstrip("/")
KNOWN_SERVERS = ("lab", "plane", "media")
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
EXPECT = re.compile(r"^(lab|plane|media):[A-Za-z0-9_.-]{1,80}$")
NEEDS_ADMIN = {"required", "stale"}
MAX_NAMES = 80


def die(msg, code=1):
    print(f"FAILED: {msg}", file=sys.stderr)
    sys.exit(code)


def vault_secret():
    for v in ("VAULT_ADDR", "VAULT_CACERT", "VAULT_TOKEN"):
        if not os.environ.get(v):
            die(f"{v} is not set, so nothing was examined.")
    ctx = ssl.create_default_context(cafile=os.environ["VAULT_CACERT"])
    req = urllib.request.Request(
        f"{os.environ['VAULT_ADDR']}/v1/{SECRET_PATH}",
        headers={"X-Vault-Token": os.environ["VAULT_TOKEN"]},
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            data = json.load(r)["data"]["data"]
    except urllib.error.HTTPError as e:
        die(f"Vault answered {e.code} for {SECRET_PATH}. Run scripts/seed-mcp-portal-sync.sh, and apply vault-config/mcp-portal-sync.tf.")
    except Exception as e:  # noqa: BLE001 - report the class only, never a message that might echo a value
        die(f"Vault read failed ({type(e).__name__}).")
    if not data.get("api_token") or not re.fullmatch(r"[0-9a-f]{32}", data.get("account_id", "")):
        die(f"{SECRET_PATH} lacks api_token or a 32-hex account_id.")
    return data["api_token"], data["account_id"]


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
        with urllib.request.urlopen(req, timeout=90) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        hint = " The token needs Account > MCP Portals > Edit." if e.code in (401, 403) else ""
        raise RuntimeError(f"Cloudflare answered HTTP {e.code}.{hint}") from None
    except Exception as e:  # noqa: BLE001 - the class only
        raise RuntimeError(f"the call failed ({type(e).__name__})") from None
    if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("result"), dict):
        raise RuntimeError("Cloudflare answered without success and a result object")
    return body["result"]


def judge(server, result, expected):
    """Return (ok, lines) for one server's result."""
    lines, ok = [], True
    status = result.get("status")
    auth = result.get("authentication_status")
    tools = result.get("tools")
    names = sorted({t.get("name") for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)
                    and NAME.match(t["name"])}) if isinstance(tools, list) else []
    lines.append(f"{server}: status={safe(status, 20)} sign-in={safe(auth, 20)} tools={len(names)} "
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
            ok, lines = judge(server, ask(token, account, server, a.mode), wanted[server])
        except RuntimeError as e:
            ok, lines = False, [f"{server}: {e}"]
        for line in lines:
            print(line)
        ready, failed = ready + (1 if ok else 0), failed + (0 if ok else 1)
    print(f"{a.mode}: asked {len(servers)} server(s); ready {ready}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
