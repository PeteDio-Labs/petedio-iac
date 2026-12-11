#!/usr/bin/env python3
"""Test the protected gate of scripts/vault-config-guard.py (PET-1028).

Run: python3 scripts/test-vault-config-guard-protected.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile

spec = importlib.util.spec_from_file_location("g", os.path.join(os.path.dirname(os.path.abspath(__file__)), "vault-config-guard.py"))
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

ran, failures = 0, []


def check(name, ok, detail=""):
    global ran
    ran += 1
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else ": %s" % (detail,)))
    if not ok:
        failures.append(name)


CONF = {"provider_config": {"vault": {"name": "vault", "full_name": "registry.terraform.io/hashicorp/vault"}},
        "root_module": {"resources": [{"address": "vault_policy.n", "mode": "managed", "type": "vault_policy", "provider_config_key": "vault"}]}}


def rc(addr, typ, actions, after=None, before=None, unknown=None, sensitive=None):
    return {"address": addr, "type": typ, "change": {"actions": actions, "before": before, "after": after,
                                                     "after_unknown": unknown or {}, "after_sensitive": sensitive or {}}}


def run(changes, extra=("--protected",)):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"resource_changes": changes, "configuration": CONF}, f)
    f.close()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = g.main([f.name, *extra])
    os.unlink(f.name)
    return code, buf.getvalue()


def pol(name, text, addr=None, actions=("update",), was=None):
    before = {"name": name if was is None else was, "policy": 'path "kv/old" {\n  capabilities = ["read"]\n}'} if "create" not in actions else None
    return rc(addr or "vault_policy." + name.replace("-", "_"), "vault_policy", list(actions), {"name": name, "policy": text}, before)


def P(*stanzas):
    return "\n".join('path "%s" {\n  capabilities = [%s]\n}' % (p, ", ".join('"%s"' % c for c in caps)) for p, caps in stanzas)


def ok(changes):
    code, out = run(changes if isinstance(changes, list) else [changes])
    return code == 0 and "REFUSED" not in out


def no(changes):
    code, out = run(changes if isinstance(changes, list) else [changes])
    return code == 1 and "REFUSED" in out


IAC = "PeteDio-Labs/petedio-iac"
WF = IAC + "/.github/workflows/terraform.yml@refs/heads/main"
JWT = {"role_name": "terraform", "backend": "jwt-github", "role_type": "jwt", "user_claim": "actor",
       "bound_audiences": ["https://github.com/PeteDio-Labs"], "bound_claims_type": "string",
       "bound_claims": {"repository": IAC, "ref": "refs/heads/main", "workflow_ref": WF, "event_name": "push"},
       "token_policies": ["terraform"], "token_ttl": 600, "token_max_ttl": 600}


def jwt(before=JWT, unknown=None, **kw):
    return rc("vault_jwt_auth_backend_role.x", "vault_jwt_auth_backend_role", ["update"] if before else ["create"], dict(JWT, **kw), before, unknown)


# Policies that pass.
code, out = run([pol("terraform", P(("kv/data/iac/*", ["read"]), ("kv/data/services/+/db", ["read", "list"]), ("kv/metadata/", ["list"])))])
check("a policy of kv reads with wildcards passes, and its paths are printed", code == 0 and "policy path kv/data/iac/*: - -> read" in out, out)
check("the run says what it examined", "examined 1 resource changes: 1 to apply, 0 refused" in out, out)
check("a write on kv passes: kv is the one secret mount", ok(pol("ansible", P(("kv/data/admin/*", ["create", "update", "read"])))))
check("a new policy passes", ok(pol("new-thing", P(("kv" + "/data/services/new-thing", ["read"])), actions=("create",))))
check("self-service token paths, a named signing path, a system read and a deny pass",
      ok(pol("media-ci", P(("auth/token/renew-self", ["update"]), ("auth/token/lookup-self", ["read"]),
                           ("ssh-client-signer/sign/deploy-media", ["update"]), ("sys/health", ["read"]), ("sys/generate-root*", ["deny"])))))
REISSUE = ('path "auth/token/create/claude-ops" {\n  capabilities = ["update"]\n  required_parameters = ["explicit_max_ttl"]\n'
           '  allowed_parameters = {\n    "explicit_max_ttl" = ["2160h"]\n  }\n}\n# a comment\n'
           'path "kv/data/handoff/claude-ops-token" {\n  capabilities = ["create", "update"]\n}')
check("a tabled grant passes for the policy that owns the row, with parameter attributes in the stanza", ok(pol("claude-ops-reissue", REISSUE)))
check("the snapshot policy's tabled read passes", ok(pol("vault-snapshot", P(("sys/storage/raft/snapshot", ["read"]), ("kv/data/services/vault-snapshots", ["read"])))))

# Grants that need a row and have none.
for name, stanza in (
    ("a write on policies", ("sys/policies/acl/x", ["update"])),
    ("a write on every policy", ("sys/policies/acl/*", ["create", "update"])),
    ("a write on the legacy policy endpoint", ("sys/policy/x", ["update"])),
    ("a write under sys by a glob", ("sys/*", ["update"])),
    ("a write reached by a + segment", ("+/policies/acl/x", ["update"])),
    ("a write reached by a bare glob", ("*", ["update"])),
    ("a read of everything by a bare glob", ("*", ["read"])),
    ("a write reached by a short glob", ("s*", ["update"])),
    ("sudo on a system read", ("sys/audit", ["read", "sudo"])),
    ("a write on an auth role", ("auth/jwt-github/role/x", ["update"])),
    ("a token mint", ("auth/token/create", ["update"])),
    ("a write on identity", ("identity/entity/*", ["update"])),
    ("a write on the SSH CA", ("ssh-client-signer/config/ca", ["update"])),
    ("a write on SSH roles", ("ssh-client-signer/roles/*", ["create"])),
    ("a wildcard signing path", ("ssh-client-signer/sign/*", ["update"])),
    ("signing as pedro", ("ssh-client-signer/sign/pedro", ["update"])),
    ("signing with more than update", ("ssh-client-signer/sign/deploy-media", ["update", "create"])),
    ("an SSH key issue path", ("ssh-client-signer/issue/deploy-media", ["update"])),
    ("a write on a mount nobody listed", ("transit/keys/x", ["update"])),
    ("a write on cubbyhole", ("cubbyhole/x", ["update"])),
    ("a read of cubbyhole", ("cubbyhole/*", ["read"])),
    ("a snapshot read without a row", ("sys/storage/raft/snapshot", ["read"])),
    ("a read of raw storage", ("sys/raw/*", ["read"])),
    ("a system read wide enough to cover a snapshot", ("sys/*", ["read"])),
    ("a forced lease revoke", ("sys/leases/revoke-prefix/*", ["update"])),
    ("a response-wrapping write", ("sys/wrapping/wrap", ["update"])),
):
    check("refused: " + name, no(pol("terraform", P(("kv/data/x", ["read"]), stanza))))
check("the tabled grant under another policy name is refused", no(pol("terraform", P(("auth/token/create/claude-ops", ["update"])))))
check("a tabled grant with one more capability is refused", no(pol("claude-ops-reissue", P(("auth/token/create/claude-ops", ["update", "sudo"])))))

# Policy text Vault 2.0.1 reads differently from a loose reader. Each was a real grant.
S = 'path "kv/x" {\n  capabilities = ["read"]\n}\n'
for name, text in (
    ("a leading slash, which Vault strips", 'path "/sys/policies/acl/*" {\n  capabilities = ["update"]\n}'),
    ("the legacy policy attribute beside capabilities", 'path "sys/policies/acl/*" {\n  capabilities = ["read"]\n  policy = "sudo"\n}'),
    ("the legacy policy attribute alone", 'path "sys/policies/acl/*" {\n  policy = "write"\n}'),
    ("a quoted capabilities key, which Vault merges", 'path "sys/policies/acl/*" {\n  capabilities = ["read"]\n  "capabilities" = ["update"]\n}'),
    ("a comment after code that holds a quote", S + 'path "kv/y" { # "\n  capabilities = ["read"]\n}\npath "sys/policies/acl/*" {\n  policy = "write"\n}'),
    ("a slash comment after code", S.replace('{\n', '{ // "\n', 1)),
    ("an escaped quote in a parameter", 'path "kv/x" {\n  capabilities = ["read"]\n  allowed_parameters = {\n    "a" = ["\\""]\n  }\n}'),
    ("JSON form", '{"path": {"sys/*": {"capabilities": ["update"]}}}'),
    ("text outside a stanza", S + "locals { }"),
    ("a block comment", '/* x */ ' + S),
    ("a heredoc", 'path "kv/x" {\n  capabilities = <<EOT\nread\nEOT\n}'),
    ("two capabilities lists", 'path "kv/x" {\n  capabilities = ["read"]\n  capabilities = ["update"]\n}'),
    ("no capabilities list", 'path "kv/x" {\n  min_wrapping_ttl = "1s"\n}'),
    ("a path given twice", P(("kv/x", ["read"]), ("kv/x", ["update"]))),
    ("a path given twice, once with a trailing slash", P(("kv/x", ["read"]), ("kv/x/", ["update"]))),
    ("an unknown capability", P(("kv/x", ["root"]))),
    ("an unclosed stanza", 'path "kv/x" {\n  capabilities = ["read"]\n'),
    ("a glob in the middle of a path", P(("kv/*/x", ["read"]))),
    ("a + inside a segment", P(("kv/a+b", ["read"]))),
    ("a carriage return", S.replace("\n", "\r\n")),
    ("a character outside ASCII", S.replace("kv/x", "kv/\u0445")),
    ("an empty path", P(("", ["read"]))),
    ("a line separator inside a comment", "# note\u2028path \"sys/policies/acl/*\" { capabilities = [\"update\"] }\n" + S),
    ("a next-line character inside a comment", "# note\x85" + S),
    ("a dot-dot path", P(("kv/../sys/policies/acl/x", ["update"]))),
):
    check("refused as unreadable: " + name, no(pol("terraform", text)))
check("a comment with an arrow and a dash is read past", ok(pol("terraform", "# reads \u2192 kv \u2014 only\n" + S)))
check("a policy whose text is unknown until apply is refused",
      no(rc("vault_policy.x", "vault_policy", ["create"], {"name": "x", "policy": None}, unknown={"policy": True})))

# Mac-only things, and names in any letter case (Vault lowercases a name).
for name, change in (
    ("the protected apply's own policy", pol("vault-protected-apply", S)),
    ("the gated apply's policy", pol("vault-config-apply", S)),
    ("the break-glass policy", pol("breakglass-247", S)),
    ("a Mac-only name under a plain address", pol("vault-protected-apply", S, addr="vault_policy.innocent")),
    ("a plain name under a Mac-only address", pol("innocent", S, addr="vault_policy.vault_protected_apply")),
    ("a Mac-only name in capitals", pol("Vault-Protected-Apply", S, addr="vault_policy.innocent", actions=("create",))),
    ("break-glass in capitals", pol("BREAKGLASS-247", S, addr="vault_policy.innocent", actions=("create",))),
    ("any name in capitals", pol("Terraform", S, addr="vault_policy.t", actions=("create",))),
    ("a name without the dash", pol("vault-protected", S, addr="vault_policy.t", actions=("create",))),
    ("a name with a space", pol("terraform x", S, addr="vault_policy.t", actions=("create",))),
    ("a policy named root", pol("root", S, actions=("create",))),
    ("an update that renames a policy", pol("terraform", S, was="other")),
    ("a delete", pol("terraform", S, actions=("delete",))),
    ("a replace", pol("terraform", S, actions=("delete", "create"))),
    ("an auth mount", rc("vault_auth_backend.x", "vault_auth_backend", ["create"], {"type": "userpass"})),
    ("the JWT mount's config", rc("vault_jwt_auth_backend.github", "vault_jwt_auth_backend", ["update"], {"path": "jwt-github"})),
    ("a secret mount", rc("vault_mount.kv", "vault_mount", ["update"], {"path": "kv"})),
    ("MFA", rc("vault_identity_mfa_totp.b", "vault_identity_mfa_totp", ["update"], {})),
    ("the SSH CA", rc("vault_ssh_secret_backend_ca.c", "vault_ssh_secret_backend_ca", ["update"], {})),
    ("a quota", rc("vault_quota_rate_limit.g", "vault_quota_rate_limit", ["update"], {"name": "g", "rate": 50}, {"name": "g"})),
    ("a type the guard has never seen", rc("vault_generic_endpoint.x", "vault_generic_endpoint", ["create"], {"path": "sys/x"})),
    ("a sensitive value", rc("vault_policy.t", "vault_policy", ["create"], {"name": "t", "policy": S}, sensitive={"policy": True})),
    ("a namespace", rc("vault_policy.t", "vault_policy", ["create"], {"name": "t", "policy": S, "namespace": "n"})),
    ("a policy attribute the guard does not read", rc("vault_policy.t", "vault_policy", ["create"], {"name": "t", "policy": S, "extra": "x"})),
):
    check("refused: " + name, no(change))
check("refused: one policy name at two addresses", no([pol("same", S, addr="vault_policy.a"), pol("same", S, addr="vault_policy.b")]))

# JWT roles.
check("a JWT role bound to a workflow file on main passes on update", ok(jwt()))
check("the same role passes on create", ok(jwt(before=None)))
check("a role bound by sub passes", ok(jwt(before=None, bound_claims={"sub": "repo:PeteDio-Labs/petedio-pm:ref:refs/heads/main"})))
check("a role may narrow its event", ok(jwt(before=dict(JWT, bound_claims=dict(JWT["bound_claims"], event_name="push,workflow_dispatch")))))
for name, kw in (
    ("a role that carries the protected apply's policy", {"token_policies": ["terraform", "vault-protected-apply"]}),
    ("a role that carries it in capitals", {"token_policies": ["Vault-Protected-Apply"]}),
    ("a role that carries break-glass", {"token_policies": ["breakglass-247"]}),
    ("a role that carries root", {"token_policies": ["root"]}),
    ("a role with no policy", {"token_policies": []}),
    ("a role named like the gated apply", {"role_name": "vault-config-apply"}),
    ("a role bound to a repository alone", {"bound_claims": {"repository": IAC}}),
    ("a role bound to a repository and a branch, with no workflow file", {"bound_claims": {"repository": IAC, "ref": "refs/heads/main"}}),
    ("a role bound to no repository", {"bound_claims": {"ref": "refs/heads/main", "workflow_ref": WF}}),
    ("a role bound to another owner", {"bound_claims": dict(JWT["bound_claims"], repository="evil/petedio-iac")}),
    ("a role bound to an owner that only starts the same", {"bound_claims": dict(JWT["bound_claims"], repository="PeteDio-Labs-evil/x")}),
    ("a role bound to one good and one bad repository", {"bound_claims": dict(JWT["bound_claims"], repository=IAC + ",evil/x")}),
    ("a role bound to a workflow file on a branch", {"bound_claims": dict(JWT["bound_claims"], workflow_ref=WF.replace("main", "x"))}),
    ("a role bound to a branch that is not main", {"bound_claims": dict(JWT["bound_claims"], ref="refs/heads/x")}),
    ("a role bound to a sub of another owner", {"bound_claims": {"sub": "repo:evil/x:ref:refs/heads/main"}}),
    ("a role with a claim the guard does not read", {"bound_claims": dict(JWT["bound_claims"], repository_owner="PeteDio-Labs")}),
    ("a role that drops a claim", {"bound_claims": {k: v for k, v in JWT["bound_claims"].items() if k != "event_name"}}),
    ("a role that widens its event", {"bound_claims": dict(JWT["bound_claims"], event_name="push,pull_request")}),
    ("a role with pattern claims", {"bound_claims_type": "glob"}),
    ("a role with another audience", {"bound_audiences": ["https://example.com"]}),
    ("an oidc role", {"role_type": "oidc"}),
    ("a role on another mount", {"backend": "jwt-other"}),
    ("a role with another user claim", {"user_claim": "email"}),
    ("a role with a week-long token", {"token_max_ttl": 604800}),
    ("a role whose ttl is text", {"token_max_ttl": "forever"}),
    ("a role with a periodic token", {"token_period": 2592000}),
    ("a role with a batch token", {"token_type": "batch"}),
    ("a role with claim mappings", {"claim_mappings": {"a": "b"}}),
    ("a role with a bound subject", {"bound_subject": "x"}),
    ("a role with an attribute nobody has judged", {"some_new_attribute": "x"}),
):
    check("refused: " + name, no(jwt(**kw)))
check("refused: a role whose policies are unknown until apply", no(jwt(unknown={"token_policies": True})))
check("refused: a role whose claims are unknown until apply", no(jwt(unknown={"bound_claims": True})))
check("refused: a role that is renamed", no(jwt(before=dict(JWT, role_name="other"))))

# AppRole roles.
AR = {"role_name": "ansible", "backend": "approle", "role_id": "abc", "token_policies": ["ansible"], "token_ttl": 1200, "token_max_ttl": 3600,
      "bind_secret_id": True, "secret_id_bound_cidrs": ["192.168.50.0/24"], "token_bound_cidrs": ["192.168.50.0/24"], "secret_id_ttl": 86400}


def approle(before=AR, unknown=None, **kw):
    return rc("vault_approle_auth_backend_role.a", "vault_approle_auth_backend_role", ["update"] if before else ["create"], dict(AR, **kw), before, unknown)


check("an AppRole role with its addresses and policy passes", ok(approle()))
check("an AppRole role may narrow its addresses", ok(approle(token_bound_cidrs=["192.168.50.247/32"])))
check("a new AppRole role passes when Vault makes its id", ok(approle(before=None, role_id=None, unknown={"role_id": True})))
for name, before, kw in (
    ("carries a Mac-only policy", AR, {"token_policies": ["vault-config-apply"]}),
    ("carries break-glass in capitals", AR, {"token_policies": ["Breakglass-247"]}),
    ("is named like break-glass in capitals", None, {"role_name": "Breakglass-247", "role_id": None}),
    ("signs in with no secret id", AR, {"bind_secret_id": False}),
    ("has a role id set in code", None, {"role_id": "fixed"}),
    ("changes its role id", AR, {"role_id": "other"}),
    ("signs in from anywhere", AR, {"token_bound_cidrs": ["0.0.0.0/0"]}),
    ("has no address list", AR, {"secret_id_bound_cidrs": []}),
    ("gains an address", AR, {"secret_id_bound_cidrs": ["192.168.50.0/24", "10.0.0.0/24"]}),
    ("widens its network", AR, {"token_bound_cidrs": ["192.168.0.0/16"]}),
    ("has a public address", None, {"role_id": None, "token_bound_cidrs": ["8.8.8.0/24"]}),
    ("has an address that is not one", AR, {"token_bound_cidrs": ["everywhere"]}),
    ("has a periodic token", AR, {"token_period": 86400}),
    ("has a week-long token", AR, {"token_max_ttl": 604800}),
    ("is on another mount", AR, {"backend": "approle2"}),
    ("has an attribute nobody has judged", AR, {"local_secret_ids": True}),
):
    check("refused: an AppRole role that " + name, no(approle(before=before, unknown={"role_id": True} if kw.get("role_id", 1) is None else None, **kw)))

# Token roles.
TR = {"role_name": "claude-ops", "allowed_policies": ["claude-ops"], "orphan": True, "renewable": True, "token_period": 604800, "token_explicit_max_ttl": 7776000}


def trole(before=TR, **kw):
    return rc("vault_token_auth_backend_role.t", "vault_token_auth_backend_role", ["update"] if before else ["create"], dict(TR, **kw), before)


check("a token role that keeps its policies passes", ok(trole(token_explicit_max_ttl=5184000)))
check("a new token role that lists its policies passes", ok(trole(before=None)))
for name, kw in (("no allowed_policies", {"allowed_policies": []}), ("a policy glob", {"allowed_policies_glob": ["*"]}),
                 ("a Mac-only policy", {"allowed_policies": ["breakglass-247"]}),
                 ("one more policy than it had, which a minting grant would then hand out", {"allowed_policies": ["claude-ops", "terraform"]}),
                 ("entity aliases", {"allowed_entity_aliases": ["x"]}), ("a path suffix", {"path_suffix": "x"})):
    check("refused: a token role with " + name, no(trole(**kw)))

# SSH roles: the first gate's rules.
SSH = {"name": "deploy-x", "backend": "ssh-client-signer", "key_type": "ca", "allow_user_certificates": True, "allow_user_key_ids": False,
       "allowed_users": "deploy-x", "default_user": "deploy-x", "default_critical_options": {"source-address": "192.168.50.232/32,192.168.50.233/32"},
       "allowed_critical_options": "petedio-no-overrides", "allowed_extensions": "", "ttl": "1800", "max_ttl": "1800"}


def ssh(**kw):
    after = dict(SSH, **kw)
    return rc("vault_ssh_secret_backend_role.d", "vault_ssh_secret_backend_role", ["update"], after, dict(SSH, name=after["name"]))


check("a deploy SSH role in the first gate's shape passes", ok(ssh()))
for name, kw in (("signs for pedro beside its own user", {"allowed_users": "pedro,deploy-x"}), ("is a twin of pedro", {"name": "twin", "allowed_users": "pedro", "default_user": "pedro"}),
                 ("signs for root", {"allowed_users": "root"}), ("has no source address", {"default_critical_options": {}}),
                 ("is named pedro", {"name": "pedro", "allowed_users": "pedro", "default_user": "pedro"})):
    check("refused: an SSH role that " + name, no(ssh(**kw)))

# Audit devices.
def audit(actions=("create",), **kw):
    after = dict({"type": "syslog", "path": "syslog", "options": {"tag": "vault-audit", "facility": "AUTH"}}, **kw)
    return rc("vault_audit.syslog", "vault_audit", list(actions), after, None if "create" in actions else after)


check("a new syslog audit device passes", ok(audit()))
check("a new file audit device passes", ok(audit(type="file", path="file2", options={"file_path": "/opt/vault/logs/a.log"})))
for name, change in (("a change to an audit device", audit(actions=("update",))), ("removing an audit device", audit(actions=("delete",))),
                     ("a socket device", audit(type="socket", options={"address": "203.0.113.9:9000"})),
                     ("a device that logs secrets in clear", audit(options={"tag": "x", "log_raw": "true"})),
                     ("a device that stops hashing accessors", audit(options={"hmac_accessor": "false"})),
                     ("a device in another format", audit(options={"format": "jsonx"})),
                     ("a local device flag nobody has judged", audit(local=True))):
    check("refused: " + name, no(change))

# The digest, the mix and the log.
good = pol("terraform", P(("kv/data/iac/*", ["read"])))
code, out = run([good, pol("vault-config-apply", S)])
check("one Mac-only change refuses the whole plan, and the other change is still listed as ok", code == 1 and "  ok  vault_policy.terraform" in out, out)
d = [ln for ln in run([good])[1].splitlines() if ln.startswith("plan-digest: ")][0].split(": ")[1]
check("the same plan passes its own digest", run([good], ("--protected", "--expect-digest", d))[0] == 0)
check("a different plan fails that digest",
      run([pol("terraform", P(("kv/data/iac/*", ["read", "list"])))], ("--protected", "--expect-digest", d))[0] == 1)
check("an empty plan is examined and passes", run([rc("vault_policy.a", "vault_policy", ["no-op"], {})])[0] == 0)
check("without --protected the first gate still refuses a non-deploy policy", run([good], ())[0] == 1)
code, out = run([approle(token_bound_cidrs=["192.168.50.247/32"])])
check("the log prints the values that change, so the approver reads them", '~ token_bound_cidrs: ["192.168.50.0/24"] -> ["192.168.50.247/32"]' in out, out)
code, out = run([jwt(token_policies=["terraform", "ansible"])])
check("the log prints an attached policy that is added", "token_policies: ['terraform'] -> ['terraform', 'ansible']" in out, out)

# overlaps().
for path, prefix, want in (("sys/storage/raft/snapshot", ("sys", "storage"), True), ("system/x", ("sys",), False), ("secret/sys/x", ("sys",), False),
                           ("+/storage/x", ("sys", "storage"), True), ("sy*", ("sys", "storage"), True), ("sys/*", ("sys", "raw"), True),
                           ("sys/health", ("sys", "raw"), False), ("sys", ("sys", "raw"), False), ("cubbyhole/x", ("cubbyhole",), True)):
    check("overlaps(%r, %r) is %s" % (path, prefix, want), g.overlaps(path, prefix) is want)

print("protected guard tests: ran %d checks, %d failed" % (ran, len(failures)))
sys.exit(1 if failures or ran < 180 else 0)
