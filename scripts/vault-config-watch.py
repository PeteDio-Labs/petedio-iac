#!/usr/bin/env python3
"""vault-config-watch: report what Vault holds that main does not declare (PET-993).

  vault-config-watch.py fetch <live.json>             list the names Vault holds
  vault-config-watch.py check <plan.json> <live.json> compare them with the plan

The gated apply's guard reads a change before it lands. This reads Vault afterwards, so a write
the guard never saw still shows: one made with a stolen apply token, by hand, or by a guard bug.
It is detection, and it does not undo anything.

`check` reads `terraform show -json` of a fresh plan of environments/homelab/vault-config and
the names `fetch` listed, and reports three things:

  unmanaged  a policy, jwt-github role or ssh-client-signer role in Vault that the plan does not
             manage. Names are compared exactly, never by pattern: a pattern such as deploy-*
             would call an attacker's deploy-x declared.
  missing    a name the plan manages that Vault does not hold.
  changed    a resource whose plan is not a no-op. Either Vault was edited outside Terraform, or
             a merge waits for its apply. Both mean that Vault and main disagree, and the line
             names which resources. Entries under resource_drift print as notes and are not
             counted: Terraform repeats them until an apply rewrites the state.

Limits. An edit that someone makes and reverts between two runs leaves no trace here; Vault's
audit log holds it. The job runs on the shared runners, so code on one could blind a run. A
blinded run can hide a finding. It cannot make one.

It prints names, addresses and counts, never a policy body or a claim value, because the log is
public. The last line starts `vault-config-watch:` and says what was examined.

Exit 0 = Vault matches main. 1 = a finding. 2 = bad input. 3 = a listing or the plan could not be
read, so nothing was proved. A run that examined nothing never exits 0.
"""
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request

# Policies Vault itself creates, which main cannot declare away. `default-ceiling` ships with
# Vault 2.0's agent registry: Vault adds it to an agent's ceiling policies, and it reads the
# agent's own record and two policy definitions. The Mac read it on 2026-12-06: read-only, three
# paths, attached to no role (PET-993; Pedro chose this over a Terraform declaration). The watch
# compares names, so a change to a built-in's body does not show here.
BUILTIN_POLICIES = {"default", "root", "default-ceiling"}
JWT_MOUNT, SSH_MOUNT = "jwt-github", "ssh-client-signer"
# kind -> (resource type, the attribute that holds the name, the mount the resource must be on)
KINDS = {
    "policies": ("vault_policy", "name", None),
    "jwt_roles": ("vault_jwt_auth_backend_role", "role_name", JWT_MOUNT),
    "ssh_roles": ("vault_ssh_secret_backend_role", "name", SSH_MOUNT),
}
LISTS = {"policies": "sys/policies/acl", "jwt_roles": f"auth/{JWT_MOUNT}/role", "ssh_roles": f"{SSH_MOUNT}/roles"}
QUIET = (["no-op"], ["read"])
PLAIN = re.compile(r"[A-Za-z0-9_.\-/\[\]\"]+\Z")


def show(name):
    """A name or address as one printable token. Vault and the plan choose these strings, and
    scripts/vault-config-watch-notify.py reads this output line by line: a newline, a space or a
    control character inside a name must not look like another line or another field. Anything
    outside the plain set prints as a quoted JSON string with every non-ASCII character escaped."""
    name = str(name)
    return name if PLAIN.match(name) and not name.startswith('"') else json.dumps(name)


def vault_list(addr, token, cafile, path):
    """Return the keys under a Vault list path, [] when Vault says there are none, or None on any failure."""
    req = urllib.request.Request(f"{addr.rstrip('/')}/v1/{path}?list=true", headers={"X-Vault-Token": token})
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            keys = json.load(r).get("data", {}).get("keys")
            return keys if isinstance(keys, list) else None
    except urllib.error.HTTPError as e:
        if e.code == 404:  # Vault answers a list of nothing with 404
            return []
        print(f"fetch: {path}: HTTP {e.code}", file=sys.stderr)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"fetch: {path}: {type(e).__name__}", file=sys.stderr)
    return None


def fetch(out):
    addr, token = os.environ.get("VAULT_ADDR"), os.environ.get("VAULT_TOKEN")
    if not addr or not token:
        print("fetch: VAULT_ADDR and VAULT_TOKEN must be set.", file=sys.stderr)
        return 2
    live = {kind: vault_list(addr, token, os.environ.get("VAULT_CACERT"), path) for kind, path in LISTS.items()}
    with open(out, "w") as fh:
        json.dump(live, fh)
    read = sum(v is not None for v in live.values())
    print(f"fetch: read {read} of {len(live)} listings: " + ", ".join(
        f"{k}={'unread' if v is None else len(v)}" for k, v in live.items()))
    return 0 if read == len(live) else 3


def resources(module):
    """Every resource in a planned_values module tree."""
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from resources(child)


def drifted(rc):
    """The names of the top-level attributes a drift entry changed, never their values. A note
    that names no attribute cannot be acted on: nobody can tell a provider default that Vault
    filled in from a hand edit."""
    change = rc.get("change") or {}
    before, after = change.get("before") or {}, change.get("after") or {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "attributes not read"
    names = sorted(k for k in set(before) | set(after) if not same(before.get(k), after.get(k)))
    return ",".join(show(k) for k in names)


def same(a, b):
    """Equal, where unset and empty are one value. Terraform stores an attribute the config
    leaves out as null, and the provider reads Vault's empty list, map or string back for it. That
    showed as drift on a new role (alias_metadata, oidc_scopes, token_bound_cidrs, PET-993) when
    nothing in Vault had changed. A list that gains a member, a map that gains a key and a flag
    that turns false or 0 all still differ."""
    empty = (None, [], {}, "")
    return a == b or (any(a == e and type(a) is type(e) for e in empty)
                      and any(b == e and type(b) is type(e) for e in empty))


def managed(plan):
    """kind -> the exact names the plan manages, the addresses with an unknown name, and names declared twice."""
    names, unknown, duplicate = {k: set() for k in KINDS}, [], []
    for res in resources(plan.get("planned_values", {}).get("root_module", {})):
        if res.get("mode") != "managed":
            continue
        for kind, (rtype, attr, mount) in KINDS.items():
            if res.get("type") != rtype:
                continue
            vals = res.get("values") or {}
            if mount is not None and vals.get("backend") != mount:
                if vals.get("backend") is None:
                    unknown.append(res.get("address"))
                continue
            if isinstance(vals.get(attr), str) and vals[attr]:
                if vals[attr] in names[kind]:
                    duplicate.append(f"{kind} {show(vals[attr])} ({show(res.get('address'))})")
                names[kind].add(vals[attr])
            else:
                unknown.append(res.get("address"))
    return names, unknown, duplicate


def check(plan_path, live_path):
    try:
        with open(plan_path) as fh:
            plan = json.load(fh)
        with open(live_path) as fh:
            live = json.load(fh)
    except (OSError, ValueError) as e:
        print(f"vault-config-watch: could not read the input ({type(e).__name__}); nothing was examined.")
        return 2
    if not isinstance(plan, dict) or not isinstance(live, dict):
        print("vault-config-watch: the plan or the live listing is not an object; nothing was examined.")
        return 3
    if "planned_values" not in plan or "resource_changes" not in plan:
        print("vault-config-watch: the plan holds no planned_values or resource_changes; nothing was examined.")
        return 3
    names, unknown, duplicate = managed(plan)
    findings, unread = len(duplicate), []
    for d in duplicate:
        print(f"  DUPLICATE  {d}  two addresses declare one name, so one silently replaces the other")
    for kind in KINDS:
        have = live.get(kind)
        if not isinstance(have, list) or not all(isinstance(x, str) for x in have):
            unread.append(kind)
            print(f"{kind}: UNREAD. Vault refused or failed the listing.")
            continue
        have = set(have) - (BUILTIN_POLICIES if kind == "policies" else set())
        extra, gone = sorted(have - names[kind]), sorted(names[kind] - have)
        findings += len(extra) + len(gone)
        print(f"{kind}: {len(have)} in Vault, {len(names[kind])} managed, {len(extra)} unmanaged, {len(gone)} missing")
        for n in extra:
            print(f"  UNMANAGED  {show(n)}  is in Vault and main does not declare it")
        for n in gone:
            print(f"  MISSING    {show(n)}  is declared on main and Vault does not hold it")
    changes = [rc for rc in plan.get("resource_changes", []) if rc.get("change", {}).get("actions") not in QUIET]
    # resource_drift is a note, not a finding. Terraform keeps reporting it until an apply rewrites
    # the state, even after Vault matches main again, so counting it would leave the watch red
    # with nothing to fix. A drift that still differs from main is already a CHANGED line.
    drift = plan.get("resource_drift", []) or []
    findings += len(changes)
    for rc in changes:
        print(f"  CHANGED    {show(rc.get('address'))} {rc.get('change', {}).get('actions')}  Vault and main disagree; a merge waits for its apply, or Vault was edited")
    quiet_drift = 0
    for rc in drift:
        what = drifted(rc)
        if not what:
            quiet_drift += 1        # only unset against empty: the provider's reading, not an edit
            continue
        print(f"  note: drift {show(rc.get('address'))} [{what}]  changed in Vault outside Terraform since the last apply (not counted)")
    if quiet_drift:
        print(f"drift: {quiet_drift} of {len(drift)} entries differ only in unset against empty, and are not listed")
    for addr in unknown:
        print(f"  UNKNOWN    {show(addr)}  the plan does not know this resource's name or mount")
    total = len(plan.get("resource_changes", []))
    managed_total = sum(len(v) for v in names.values())
    summary = (f"examined {total} planned resources and {len(KINDS) - len(unread)} of {len(KINDS)} live listings "
               f"({managed_total} managed names): {findings} finding(s), {len(unknown)} unknown, {len(unread)} unread")
    if unread or unknown or total == 0 or managed_total == 0:
        print(f"vault-config-watch: NOT PROVED. {summary}")
        return 3
    if findings:
        print(f"vault-config-watch: FINDINGS. {summary}")
        return 1
    print(f"vault-config-watch: ok. {summary}")
    return 0


def main(argv):
    if len(argv) == 2 and argv[0] == "fetch":
        return fetch(argv[1])
    if len(argv) == 3 and argv[0] == "check":
        return check(argv[1], argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
