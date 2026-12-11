#!/usr/bin/env python3
"""reissue-claude-ops-token.py: mint claude-ops's next Vault token and hand it to 247 through Vault.

Run by .github/workflows/reissue-claude-ops-token.yml after Pedro approves `lab-write`. The
Vault role it runs with (environments/homelab/vault-config/claude-ops-reissue.tf) can mint one
kind of token and write one path. It cannot read the path back.

  1. Mint a token against the claude-ops token role, capped at 90 days.
  2. Look the token up with itself, and check its policies, orphan flag, renewable flag and cap.
     A token with any other shape is revoked, and the run fails.
  3. Write the token to kv/handoff/claude-ops-token, and its expiry to the path's custom
     metadata, where the nightly secrets-register job reads it.

claude-ops-vault-renew on 247 reads that path each day with the token it holds, checks the same
shape, swaps its token file and revokes the old token. So the re-issue takes effect within a day,
and the old token works until then.

The token never reaches stdout, stderr, argv or a file. The last line says what the run did.

Environment: VAULT_ADDR, VAULT_TOKEN, and VAULT_CACERT when the CA is not in the system store.
Exit 0: minted, verified and handed off. Exit 1: refused or failed, and nothing usable was left
behind unless the message says so.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

ROLE = "claude-ops"
HANDOFF = "handoff/claude-ops-token"
CAP = "2160h"          # the only value the claude-ops-reissue policy admits
CAP_SECONDS = 7776000  # 90 days
PERIOD_SECONDS = 604800
WANT_POLICIES = {"claude-ops", "default"}


class Vault:
    def __init__(self, addr: str, cacert: str | None):
        self.addr = addr.rstrip("/")
        self.ctx = ssl.create_default_context(cafile=cacert or None) if self.addr.startswith("https") else None

    def call(self, method: str, path: str, token: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(f"{self.addr}/v1/{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Vault-Token": token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, context=self.ctx, timeout=20) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else {}


def fail(msg: str) -> int:
    print(f"reissue-claude-ops-token: {msg}", file=sys.stderr)
    return 1


def why(err: Exception) -> str:
    """An error's status and Vault's own words. Vault never echoes a token in an error body."""
    if isinstance(err, urllib.error.HTTPError):
        try:
            detail = "; ".join(json.loads(err.read()).get("errors") or [])
        except Exception:  # noqa: BLE001
            detail = ""
        return f"HTTP {err.code}" + (f" ({' '.join(detail.split())[:200]})" if detail else "")
    return type(err).__name__


def shape_problems(data: dict) -> list[str]:
    """Why a minted token must not ship. Empty means it has the shape claude-ops's token must have."""
    bad = []
    if set(data.get("policies") or []) != WANT_POLICIES:
        bad.append(f"policies are {sorted(data.get('policies') or [])}, not {sorted(WANT_POLICIES)}")
    if data.get("orphan") is not True:
        bad.append("it is not an orphan, so its parent's expiry would revoke it")
    if data.get("renewable") is not True:
        bad.append("it is not renewable")
    if data.get("explicit_max_ttl") != CAP_SECONDS:
        bad.append(f"explicit_max_ttl is {data.get('explicit_max_ttl')}, not {CAP_SECONDS}")
    ttl = data.get("ttl")
    if not (isinstance(ttl, int) and 0 < ttl <= PERIOD_SECONDS):
        bad.append(f"ttl is {ttl}, not within the 7-day period")
    return bad


def expiry_of(data: dict) -> dt.datetime:
    # creation_time is epoch seconds. issue_time is text that can carry a UTC offset, so it is
    # not parsed here.
    created = data["creation_time"]
    if not isinstance(created, int) or isinstance(created, bool) or created <= 0:
        raise ValueError(f"creation_time is {created!r}, not epoch seconds")
    return dt.datetime.fromtimestamp(created + CAP_SECONDS, dt.timezone.utc)


def priors(custom: dict) -> dict:
    """The two re-issues before this one, carried forward so the register can tell which token
    a host holds when a newer one was never picked up."""
    out = {}
    if custom.get("token_accessor"):
        out["prior_1"] = " ".join([custom["token_accessor"], custom.get("expires_at") or "-", custom.get("minted_at") or "-"])
        if custom.get("prior_1"):
            out["prior_2"] = custom["prior_1"]
    return out


def run(vault: Vault, token: str, run_ref: str) -> int:
    # Read what the path records before minting anything: a run that cannot carry the earlier
    # re-issues forward would erase which token the host holds.
    try:
        earlier = priors(vault.call("GET", f"kv/metadata/{HANDOFF}", token)["data"].get("custom_metadata") or {})
    except urllib.error.HTTPError as err:
        if err.code != 404:
            return fail(f"could not read kv/{HANDOFF}'s metadata: {why(err)}. Nothing was minted or written.")
        earlier = {}
    except (urllib.error.URLError, KeyError, TimeoutError, ValueError) as err:
        return fail(f"could not read kv/{HANDOFF}'s metadata: {why(err)}. Nothing was minted or written.")
    try:
        new = vault.call("POST", f"auth/token/create/{ROLE}", token, {"explicit_max_ttl": CAP})["auth"]["client_token"]
    except (urllib.error.URLError, KeyError, TimeoutError, ValueError) as err:
        return fail(f"could not mint against the {ROLE} token role: {why(err)}. Nothing was written. "
                    "If this is the first run, apply vault-config with scripts/apply-vault-config.sh.")

    def revoke() -> str:
        try:
            vault.call("POST", "auth/token/revoke-self", new)
            return "The minted token was revoked."
        except Exception as err:  # noqa: BLE001
            return f"THE MINTED TOKEN COULD NOT BE REVOKED ({why(err)}); it expires in 7 days unrenewed."

    try:
        data = vault.call("GET", "auth/token/lookup-self", new)["data"]
        bad = shape_problems(data)
        expires = expiry_of(data)
        accessor = str(data["accessor"])
        minted = (expires - dt.timedelta(seconds=CAP_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (urllib.error.URLError, KeyError, TimeoutError, ValueError) as err:
        return fail(f"could not look up the minted token: {why(err)}. {revoke()}")
    if bad:
        return fail("the minted token has the wrong shape: " + "; ".join(bad) + f". {revoke()}")

    stamp = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        vault.call("POST", f"kv/data/{HANDOFF}", token,
                   {"data": {"token": new, "expires_at": stamp, "minted_by": run_ref}})
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        return fail(f"could not write kv/{HANDOFF}: {why(err)}. {revoke()}")
    try:
        vault.call("POST", f"kv/metadata/{HANDOFF}", token,
                   {"max_versions": 3, "custom_metadata": {"expires_at": stamp, "minted_by": run_ref, "minted_at": minted,
                                                           "token_accessor": accessor, **earlier}})
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        return fail(f"the token is in kv/{HANDOFF} and 247 will pick it up, but its expiry was not "
                    f"recorded: {why(err)}. The nightly secrets-register job reports the path until a re-run records it.")
    print(f"reissue-claude-ops-token: minted 1 token (policies {sorted(WANT_POLICIES)}, orphan, renewable, "
          f"90-day cap), verified it by lookup, and wrote kv/{HANDOFF} with expires_at {stamp}. "
          "claude-ops-vault-renew on 247 picks it up at its next daily run and revokes the old token.")
    return 0


def main() -> int:
    addr, token = os.environ.get("VAULT_ADDR", ""), os.environ.get("VAULT_TOKEN", "")
    if not addr or not token:
        return fail("VAULT_ADDR and VAULT_TOKEN are required. Nothing was done.")
    run_ref = (f"reissue-claude-ops-token.yml run {os.environ['GITHUB_RUN_ID']}"
               if os.environ.get("GITHUB_RUN_ID") else "a manual run")
    return run(Vault(addr, os.environ.get("VAULT_CACERT")), token, run_ref)


if __name__ == "__main__":
    sys.exit(main())
