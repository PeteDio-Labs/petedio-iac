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


def pol(name, text, addr=None, actions=("update",)):
    return rc(addr or "vault_policy." + name.replace("-", "_"), "vault_policy", list(actions), {"name": name, "policy": text})


def P(*stanzas):
    return "\n".join('path "%s" {\n  capabilities = [%s]\n}' % (p, ", ".join('"%s"' % c for c in caps)) for p, caps in stanzas)


IAC = "PeteDio-Labs/petedio-iac"
JWT = {"role_name": "terraform", "backend": "jwt-github", "role_type": "jwt", "user_claim": "actor",
       "bound_audiences": ["https://github.com/PeteDio-Labs"], "bound_claims_type": "string",
       "bound_claims": {"repository": IAC, "ref": "refs/heads/main"}, "token_policies": ["terraform"], "token_ttl": 600, "token_max_ttl": 600}


def jwt(**kw):
    return rc("vault_jwt_auth_backend_role.x", "vault_jwt_auth_backend_role", ["update"], dict(JWT, **kw))


# Policies.
code, out = run([pol("terraform", P(("kv/data/iac/*", ["read"]), ("kv/data/services/+/db", ["read", "list"])))])
check("a policy of kv reads with wildcards passes, and its paths are printed", code == 0 and "policy path kv/data/iac/*" in out, out)
check("the run says what it examined", "examined 1 resource changes: 1 to apply, 0 refused" in out, out)
code, out = run([pol("ansible", P(("kv/data/admin/*", ["create", "update", "read"])))])
check("a write on kv passes: the secret engine is not a system path", code == 0, out)
for name, stanza in (
    ("a write on policies", ("sys/policies/acl/x", ["update"])),
    ("a write on every policy", ("sys/policies/acl/*", ["create", "update"])),
    ("a write under sys by a leading glob", ("sys/*", ["update"])),
    ("a write reached by a + segment", ("+/policies/acl/x", ["update"])),
    ("a write reached by a bare glob", ("*", ["update"])),
    ("a write reached by a short glob", ("s*", ["update"])),
    ("sudo on a system read", ("sys/audit", ["read", "sudo"])),
    ("a write on an auth role", ("auth/jwt-github/role/x", ["update"])),
    ("a token mint", ("auth/token/create", ["update"])),
    ("a write on identity", ("identity/entity/*", ["update"])),
    ("a write on the SSH CA", ("ssh-client-signer/config/ca", ["update"])),
    ("a write on SSH roles", ("ssh-client-signer/roles/*", ["create"])),
    ("a wildcard signing path", ("ssh-client-signer/sign/*", ["update"])),
    ("signing as pedro", ("ssh-client-signer/sign/pedro", ["update"])),
    ("a delete on a lease path", ("sys/leases/revoke-prefix/*", ["update"])),
):
    code, out = run([pol("terraform", P(("kv/data/x", ["read"]), stanza))])
    check("refused: " + name, code == 1 and "REFUSED" in out, out)
code, out = run([pol("media-ci", P(("auth/token/renew-self", ["update"]), ("auth/token/lookup-self", ["read"]),
                                   ("ssh-client-signer/sign/deploy-media", ["update"]), ("sys/health", ["read"]),
                                   ("sys/generate-root*", ["deny"])))])
check("self-service token paths, a named signing path, a system read and a deny pass", code == 0, out)
code, out = run([pol("claude-ops-reissue", 'path "auth/token/create/claude-ops" {\n  capabilities = ["update"]\n'
                     '  required_parameters = ["explicit_max_ttl"]\n  allowed_parameters = {\n    "explicit_max_ttl" = ["2160h"]\n  }\n}\n'
                     '# a comment\npath "kv/data/handoff/claude-ops-token" {\n  capabilities = ["create", "update"]\n}')])
check("a tabled system grant passes for the policy that owns the row, with allowed_parameters in the stanza", code == 0, out)
code, out = run([pol("terraform", P(("auth/token/create/claude-ops", ["update"])))])
check("the same grant under another policy name is refused", code == 1, out)
code, out = run([pol("claude-ops-reissue", P(("auth/token/create/claude-ops", ["update", "sudo"])))])
check("a tabled grant with one more capability is refused", code == 1, out)
for name, text in (
    ("JSON form", '{"path": {"sys/*": {"capabilities": ["update"]}}}'),
    ("text outside a stanza", 'path "kv/x" {\n  capabilities = ["read"]\n}\nlocals { }'),
    ("a block comment", '/* path "kv/x" { capabilities = ["read"] } */ path "sys/*" {\n capabilities = ["update"]\n}'),
    ("two capabilities lists", 'path "kv/x" {\n  capabilities = ["read"]\n  capabilities = ["update"]\n}'),
    ("no capabilities list", 'path "kv/x" {\n  policy = "write"\n}'),
    ("a path given twice", P(("kv/x", ["read"]), ("kv/x", ["update"]))),
    ("an unknown capability", P(("kv/x", ["root"]))),
    ("an unclosed stanza", 'path "kv/x" {\n  capabilities = ["read"]\n'),
):
    code, out = run([pol("terraform", text)])
    check("refused as unreadable: " + name, code == 1, out)
check("a policy whose text is unknown until apply is refused",
      run([rc("vault_policy.x", "vault_policy", ["update"], {"name": "x", "policy": None}, unknown={"policy": True})])[0] == 1)

# Mac-only things.
for name, change in (
    ("the protected apply's own policy", pol("vault-protected-apply", P(("kv/x", ["read"])))),
    ("the gated apply's policy", pol("vault-config-apply", P(("kv/x", ["read"])))),
    ("the break-glass policy", pol("breakglass-247", P(("kv/x", ["read"])))),
    ("a Mac-only name under a plain address", pol("vault-protected-apply", P(("kv/x", ["read"])), addr="vault_policy.innocent")),
    ("a plain name under a Mac-only address", pol("innocent", P(("kv/x", ["read"])), addr="vault_policy.vault_protected_apply")),
    ("a policy named root", pol("root", P(("kv/x", ["read"])))),
    ("a delete", pol("terraform", P(("kv/x", ["read"])), actions=("delete",))),
    ("a replace", pol("terraform", P(("kv/x", ["read"])), actions=("delete", "create"))),
    ("an auth mount", rc("vault_auth_backend.x", "vault_auth_backend", ["create"], {"type": "userpass"})),
    ("the JWT mount's config", rc("vault_jwt_auth_backend.github", "vault_jwt_auth_backend", ["update"], {"path": "jwt-github"})),
    ("a secret mount", rc("vault_mount.kv", "vault_mount", ["update"], {"path": "kv"})),
    ("MFA", rc("vault_identity_mfa_totp.b", "vault_identity_mfa_totp", ["update"], {})),
    ("the SSH CA", rc("vault_ssh_secret_backend_ca.c", "vault_ssh_secret_backend_ca", ["update"], {})),
    ("a type the guard has never seen", rc("vault_generic_endpoint.x", "vault_generic_endpoint", ["create"], {"path": "sys/x"})),
    ("the pedro SSH role", rc("vault_ssh_secret_backend_role.pedro", "vault_ssh_secret_backend_role", ["update"], {"name": "pedro"})),
    ("a sensitive value", rc("vault_policy.t", "vault_policy", ["update"], {"name": "t", "policy": P(("kv/x", ["read"]))}, sensitive={"policy": True})),
    ("a namespace", rc("vault_policy.t", "vault_policy", ["update"], {"name": "t", "policy": P(("kv/x", ["read"])), "namespace": "n"})),
):
    code, out = run([change])
    check("refused: " + name, code == 1 and "REFUSED" in out, out)
two = [pol("same", P(("kv/x", ["read"])), addr="vault_policy.a"), pol("same", P(("kv/y", ["read"])), addr="vault_policy.b")]
check("refused: one policy name at two addresses", run(two)[0] == 1)

# Roles.
check("a JWT role bound to the organization with an ordinary policy passes", run([jwt()])[0] == 0, run([jwt()])[1])
for name, kw in (
    ("a role that carries the protected apply's policy", {"token_policies": ["terraform", "vault-protected-apply"]}),
    ("a role that carries break-glass", {"token_policies": ["breakglass-247"]}),
    ("a role that carries root", {"token_policies": ["root"]}),
    ("a role named like the gated apply", {"role_name": "vault-config-apply"}),
    ("a role bound to no repository", {"bound_claims": {"ref": "refs/heads/main"}}),
    ("a role bound to another owner", {"bound_claims": {"repository": "evil/petedio-iac"}}),
    ("a role bound to one good and one bad repository", {"bound_claims": {"repository": IAC + ",evil/x"}}),
    ("a role with pattern claims", {"bound_claims_type": "glob"}),
    ("a role with another audience", {"bound_audiences": ["https://example.com"]}),
    ("an oidc role", {"role_type": "oidc"}),
    ("a role with a week-long token", {"token_max_ttl": 604800}),
    ("a role whose ttl is text", {"token_max_ttl": "forever"}),
):
    code, out = run([jwt(**kw)])
    check("refused: " + name, code == 1 and "REFUSED" in out, out)
check("refused: a role whose policies are unknown until apply",
      run([rc("vault_jwt_auth_backend_role.x", "vault_jwt_auth_backend_role", ["update"], JWT, unknown={"token_policies": True})])[0] == 1)
ar = {"role_name": "ansible", "backend": "approle", "token_policies": ["ansible"], "token_ttl": 3600, "token_max_ttl": 14400}
check("an AppRole role with an ordinary policy passes",
      run([rc("vault_approle_auth_backend_role.a", "vault_approle_auth_backend_role", ["update"], ar)])[0] == 0)
check("refused: an AppRole role that carries a Mac-only policy",
      run([rc("vault_approle_auth_backend_role.a", "vault_approle_auth_backend_role", ["update"], dict(ar, token_policies=["vault-config-apply"]))])[0] == 1)
tr = {"role_name": "claude-ops", "allowed_policies": ["claude-ops"]}
check("a token role that lists its policies passes",
      run([rc("vault_token_auth_backend_role.t", "vault_token_auth_backend_role", ["update"], tr)])[0] == 0)
for name, kw in (("no allowed_policies", {"allowed_policies": []}), ("a policy glob", {"allowed_policies_glob": ["*"]}),
                 ("a Mac-only policy", {"allowed_policies": ["breakglass-247"]})):
    check("refused: a token role with " + name,
          run([rc("vault_token_auth_backend_role.t", "vault_token_auth_backend_role", ["update"], dict(tr, **kw))])[0] == 1)
ssh = {"name": "inventory-read", "backend": "ssh-client-signer", "allowed_users": "inventory", "default_user": "inventory"}
check("an SSH role for a named user passes", run([rc("vault_ssh_secret_backend_role.i", "vault_ssh_secret_backend_role", ["update"], ssh)])[0] == 0)
for name, kw in (("root", {"allowed_users": "inventory,root"}), ("any user", {"allowed_users": "*"}), ("a template", {"allowed_users": "{{identity.entity.name}}"})):
    check("refused: an SSH role for " + name,
          run([rc("vault_ssh_secret_backend_role.i", "vault_ssh_secret_backend_role", ["update"], dict(ssh, **kw))])[0] == 1)

# Audit devices and quotas.
check("a new audit device passes", run([rc("vault_audit.syslog", "vault_audit", ["create"], {"type": "syslog", "path": "syslog"})])[0] == 0)
check("refused: a change to an audit device", run([rc("vault_audit.file", "vault_audit", ["update"], {"type": "file"})])[0] == 1)
check("refused: removing an audit device", run([rc("vault_audit.file", "vault_audit", ["delete"], None)])[0] == 1)
check("a quota change passes", run([rc("vault_quota_rate_limit.g", "vault_quota_rate_limit", ["update"], {"name": "g", "rate": 50})])[0] == 0)

# The digest and the mix.
good = pol("terraform", P(("kv/data/iac/*", ["read"])))
code, out = run([good, pol("vault-config-apply", P(("kv/x", ["read"])))])
check("one Mac-only change refuses the whole plan, and the other change is still listed as ok", code == 1 and "  ok  vault_policy.terraform" in out, out)
d = [ln for ln in run([good])[1].splitlines() if ln.startswith("plan-digest: ")][0].split(": ")[1]
check("the same plan passes its own digest", run([good], ("--protected", "--expect-digest", d))[0] == 0)
check("a different plan fails that digest",
      run([pol("terraform", P(("kv/data/iac/*", ["read", "list"])))], ("--protected", "--expect-digest", d))[0] == 1)
check("an empty plan is examined and passes", run([rc("vault_policy.a", "vault_policy", ["no-op"], {})])[0] == 0)
check("without --protected the first gate still refuses a non-deploy policy", run([good], ())[0] == 1)

# overlaps().
for path, prefix, want in (("sys/policies/acl/x", ("sys",), True), ("system/x", ("sys",), False), ("secret/sys/x", ("sys",), False),
                           ("+/x", ("sys",), True), ("sy*", ("sys",), True), ("sys*", ("sys",), True), ("syst*", ("sys",), True),
                           ("ssh-client-signer/+/ca", ("ssh-client-signer", "config"), True), ("ssh-client-signer", ("ssh-client-signer", "config"), False),
                           ("ssh-client-signer/c*", ("ssh-client-signer", "config"), True), ("ssh-client-signer/sign/x", ("ssh-client-signer", "config"), False)):
    check("overlaps(%r, %r) is %s" % (path, prefix, want), g.overlaps(path, prefix) is want)

print("protected guard tests: ran %d checks, %d failed" % (ran, len(failures)))
sys.exit(1 if failures or ran < 80 else 0)
