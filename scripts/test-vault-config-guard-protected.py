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


def held(name, text=None):
    """A policy main already holds, unchanged in this plan."""
    after = {"name": name, "policy": text or P(("kv/data/iac/minio", ["read"]))}
    return rc("vault_policy.held_" + name.replace("-", "_"), "vault_policy", ["no-op"], after, after)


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
check("a write on kv passes: kv is the one secret mount", ok(pol("ansible", P(("kv/data/iac/*", ["create", "update", "read"])))))
# kv/admin holds the root token: any path that could match under it is refused, whatever the capability.
K = "kv" + "/"  # Built here so the register scan does not read these fixtures as secrets in use.
for path in (K + "data/admin/*", K + "data/admin/root", K + "metadata/admin/*", K + "data/+", K + "data/+/root", K + "+/admin/x", K + "*", K + "data/*",
             K + "data/adm*", K + "da*", K + "subkeys/admin/x", K + "destroy/admin/x", K + "+/+/x"):
    check("a read of %s is refused: it could match kv/admin" % path, no(pol("ci-cache", P((path, ["read"])))))
for path in ("k*", "kv*", "*", "+/data/admin/x", "+/+/admin/root", "+", "k*/data/admin/x", "+/x"):
    check("a read of %s is refused: a wildcard on the mount name" % path, no(pol("ci-cache", P((path, ["read"])))))
    check("a new role may not attach a held policy that reads %s" % path, no([jwt(before=None), held("terraform", P((path, ["read", "list"])))]))
check("a path with a dot segment is refused", no(pol("ci-cache", P((K + "data/./admin/x", ["read"])))))
check("a deny on a wildcard mount passes", ok(pol("ci-cache", P(("+/data/admin/*", ["deny"]), (K + "data/iac/minio", ["read"])))))
check("a policy may sign for a deploy role", ok(pol("ci-cache", P(("ssh-client-signer/sign/deploy-plane", ["update"])))))
check("a policy may not sign for a role that is not deploy-*", no(pol("ci-cache", P(("ssh-client-signer/sign/inventory-read", ["update"])))))
for caps in (["create", "update"], ["read", "delete"]):
    check("a new role may not attach a held policy with %s on secrets" % caps, no([jwt(before=None), held("terraform", P((K + "data/iac/minio", caps)))]))
check("a new role with a negative token_ttl is refused", no([jwt(before=None, token_ttl=-1), held("terraform")]))
for k, v in (("bound_subject", "x"), ("token_bound_cidrs", ["192.168.50.232/32"]), ("token_num_uses", 1)):
    check("a JWT update that drops %s is refused" % k, no(jwt(before=dict(JWT, **{k: v}))))
check("a deny on kv/admin passes", ok(pol("ci-cache", P(("kv/data/admin/*", ["deny"]), ("kv/data/iac/minio", ["read"])))))
check("a write to the kv mount's own settings is refused", no(pol("ci-cache", P(("kv/config", ["update"])))))
check("a sibling of admin passes", ok(pol("ci-cache", P((K + "data/administrators/x", ["read"])))))
# A string that holds a dollar sign or a brace can swallow later lines in Vault's parser.
HIDE = ('path "kv/data/iac/minio" {\n  capabilities = ["read"]\n  required_parameters = ["${", "{"]\n}\n'
        '# }"] } path "sys/*" { capabilities = ["create","update","delete","sudo","read","list"] }')
check("a stanza hidden by an interpolation and a comment is refused", no(pol("ci-cache", HIDE)))
for bad in ("${", "$", "{", "}", "a{b"):
    check("a parameter string holding %r is refused" % bad,
          no(pol("ci-cache", 'path "kv/data/iac/minio" {\n  capabilities = ["read"]\n  required_parameters = ["%s"]\n}' % bad)))
    check("an allowed_parameters value holding %r is refused" % bad,
          no(pol("ci-cache", 'path "kv/data/iac/minio" {\n  capabilities = ["update"]\n  allowed_parameters = {\n    "a" = ["%s"]\n  }\n}' % bad)))
for bad in ("# $x", "// ${", "# a $ b"):
    check("a comment holding %r is refused" % bad, no(pol("ci-cache", bad + "\n" + P(("kv/data/iac/minio", ["read"])))))
check("a comment with a brace and a quote passes, because no string can run on into it",
      ok(pol("ci-cache", '# adds `plane = {}` and says "x"\n' + P(("kv/data/iac/minio", ["read"])))))
check("a plain comment passes", ok(pol("ci-cache", "# reads one secret (PET-1)\n" + P(("kv/data/iac/minio", ["read"])))))
check("the default policy is Mac-only", no(pol("default", P(("kv/data/iac/minio", ["read"])))))
check("a policy that sets a namespace is refused",
      no(rc("vault_policy.n", "vault_policy", ["create"], {"name": "ci-cache", "policy": P(("kv/data/iac/minio", ["read"])), "namespace": "x"})))
check("a self-service path with more than its capability is refused", no(pol("ci-cache", P(("auth/token/renew-self", ["update", "sudo"])))))
check("the mac-code-ide policy (mac-steps.tf, PET-1060) passes the protected apply",
      ok(pol("mac-code-ide", P(("kv" + "/data/coding-interview/deploy-key", ["read"])), actions=("create",))))
check("the mac-llm-gateway-coder policy (mac-steps.tf, PET-1082) passes the protected apply",
      ok(pol("mac-llm-gateway-coder", P(("kv" + "/data/services/llm-gateway-coder", ["read"]), ("kv" + "/metadata/services/llm-gateway-coder", ["read"])), actions=("create",))))
check("the otto-pete-ai policy (otto.tf, PET-1228) passes the protected apply",
      ok(pol("otto-pete-ai", P(("kv" + "/data/services/llm-gateway-coder", ["read"]), ("kv" + "/metadata/services/llm-gateway-coder", ["read"]),
                               ("kv" + "/data/callers/internal/llm-gateway-shared", ["read"]), ("kv" + "/metadata/callers/internal/llm-gateway-shared", ["read"])), actions=("create",))))
check("a policy that adds kv/admin to the otto-pete-ai reads is refused",
      no(pol("otto-pete-ai", P(("kv" + "/data/services/llm-gateway-coder", ["read"]), ("kv" + "/data/admin/probe", ["read"])), actions=("create",))))
check("a new policy passes", ok(pol("new-thing", P(("kv" + "/data/services/new-thing", ["read"])), actions=("create",))))
check("self-service token paths, a named signing path, a system read and a deny pass",
      ok(pol("media-ci", P(("auth/token/renew-self", ["update"]), ("auth/token/lookup-self", ["read"]),
                           ("ssh-client-signer/sign/deploy-media", ["update"]), ("sys/health", ["read"]), ("sys/generate-root*", ["deny"])))))
REISSUE = ('path "auth/token/create/claude-ops" {\n  capabilities = ["update"]\n  required_parameters = ["explicit_max_ttl"]\n'
           '  allowed_parameters = {\n    "explicit_max_ttl" = ["2160h"]\n  }\n}\n# a comment\n'
           'path "kv/data/services/secrets-register" {\n  capabilities = ["create", "update"]\n}')
check("a tabled grant passes for the policy that owns the row, with parameter attributes in the stanza", ok(pol("claude-ops-reissue", REISSUE)))
check("the snapshot policy's tabled read passes", ok(pol("vault-snapshot", P(("sys/storage/raft/snapshot", ["read"]), ("kv/data/services/vault-snapshots", ["read"])))))

# The patch window's two roles (lab-window.yml): the signing policy has a row, the watch's does not need one.
WIN = P(("ssh-client-signer/sign/lab-runner", ["update"]), (K + "data/services/secrets-register", ["read"]))
check("the lab-window policy may sign for lab-runner: it has a row", ok(pol("lab-window", P(("ssh-client-signer/sign/lab-runner", ["update"])))))
check("another policy may not sign for lab-runner", no(pol("ci-cache", P(("ssh-client-signer/sign/lab-runner", ["update"])))))
check("the lab-window row grants nothing more: a second capability is refused",
      no(pol("lab-window", P(("ssh-client-signer/sign/lab-runner", ["update", "create"])))))
check("the lab-window row grants nothing more: another sign path is refused",
      no(pol("lab-window", P(("ssh-client-signer/sign/pedro", ["update"])))))
SIGN = P(("ssh-client-signer/sign/lab-runner", ["update"]))
LW_CLAIMS = {"repository": IAC, "ref": "refs/heads/main", "event_name": "schedule",
             "workflow_ref": IAC + "/.github/workflows/lab-window.yml@refs/heads/main"}
LW_ROLE = dict(role_name="lab-window", token_policies=["lab-window"], bound_claims=LW_CLAIMS)
check("the lab-window role, with its exact claims, may gain the lab-window policy",
      ok([jwt(before=None, **LW_ROLE), held("lab-window", SIGN)]))
LWD_CLAIMS = dict(LW_CLAIMS, event_name="workflow_dispatch")
LWD_ROLE = dict(role_name="lab-window-dispatch", token_policies=["lab-window"], bound_claims=LWD_CLAIMS)
check("the lab-window-dispatch role, with the dispatch event, may gain the lab-window policy",
      ok([jwt(before=None, **LWD_ROLE), held("lab-window", SIGN)]))
check("the lab-window role may not take the dispatch event by an update: a role may not widen",
      no([jwt(before=dict(LW_ROLE), **dict(LW_ROLE, bound_claims=dict(LW_CLAIMS, event_name="schedule,workflow_dispatch"))), held("lab-window", SIGN)]))
check("the dispatch role may not take the schedule event under its own name",
      no([jwt(before=None, **dict(LWD_ROLE, bound_claims=dict(LWD_CLAIMS, event_name="schedule"))), held("lab-window", SIGN)]))
check("the dispatch role with a list of events is refused",
      no([jwt(before=None, **dict(LWD_ROLE, bound_claims=dict(LWD_CLAIMS, event_name="schedule,workflow_dispatch"))), held("lab-window", SIGN)]))
check("the dispatch role on a branch other than main is refused",
      no([jwt(before=None, **dict(LWD_ROLE, bound_claims=dict(LWD_CLAIMS, ref="refs/heads/evil"))), held("lab-window", SIGN)]))
check("the dispatch role under another name is refused",
      no([jwt(before=None, **dict(LWD_ROLE, role_name="lab-window-x")), held("lab-window", SIGN)]))
check("a role of the right name with another workflow may not gain it",
      no([jwt(before=None, **dict(LW_ROLE, bound_claims=dict(LW_CLAIMS, workflow_ref=IAC + "/.github/workflows/evil.yml@refs/heads/main"))), held("lab-window", SIGN)]))
check("a role of the right name that drops event_name may not gain it",
      no([jwt(before=None, **dict(LW_ROLE, bound_claims={k: v for k, v in LW_CLAIMS.items() if k != "event_name"})), held("lab-window", SIGN)]))
check("a role of the right name on a push event may not gain it",
      no([jwt(before=None, **dict(LW_ROLE, bound_claims=dict(LW_CLAIMS, event_name="push"))), held("lab-window", SIGN)]))
check("another role name may not gain it", no([jwt(before=None, **dict(LW_ROLE, role_name="evil")), held("lab-window", SIGN)]))
check("the terraform role may not gain it", no([jwt(before=None, token_policies=["lab-window"]), held("lab-window", SIGN)]))
check("an update that adds it to the terraform role is refused",
      no([jwt(token_policies=["terraform", "lab-window"]), held("lab-window", SIGN)]))
check("a role may NOT gain a held policy that signs for lab-runner under another name",
      no([jwt(before=None), held("terraform", SIGN)]))
APP = {"role_name": "evil", "backend": "approle", "token_policies": ["lab-window"], "bind_secret_id": True, "token_ttl": 600, "token_max_ttl": 600,
       "secret_id_ttl": 600, "secret_id_num_uses": 1, "token_num_uses": 1, "secret_id_bound_cidrs": ["192.168.50.0/24"], "token_bound_cidrs": ["192.168.50.0/24"]}
check("an AppRole may not gain it",
      no([rc("vault_approle_auth_backend_role.x", "vault_approle_auth_backend_role", ["create"], APP, None), held("lab-window", SIGN)]))
check("a token role may not allow it",
      no([rc("vault_token_auth_backend_role.x", "vault_token_auth_backend_role", ["create"],
             {"role_name": "evil", "allowed_policies": ["lab-window"], "orphan": True, "renewable": False, "token_explicit_max_ttl": 600}, None), held("lab-window", SIGN)]))
check("a later edit to lab-window that adds a deploy signing path is refused",
      no(pol("lab-window", P(("ssh-client-signer/sign/lab-runner", ["update"]), ("ssh-client-signer/sign/deploy-x", ["update"])))))
check("a later edit to lab-window that writes kv is refused",
      no(pol("lab-window", P(("ssh-client-signer/sign/lab-runner", ["update"]), (K + "data/services/x", ["create", "update"])))))
check("a later edit to lab-window that keeps the row and adds a kv read passes",
      ok(pol("lab-window", P(("ssh-client-signer/sign/lab-runner", ["update"]), (K + "data/services/secrets-register", ["read"])))))
check("the watch policy is a plain kv read and passes", ok(pol("lab-window-watch", P((K + "data/services/secrets-register", ["read"])), actions=("create",))))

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
    ("a path given twice", P(("kv/x", ["read"]), ("kv/x", ["list"]))),
    ("a path given twice, once with a trailing slash", P(("kv/x", ["read"]), ("kv/x/", ["list"]))),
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
check("the same role passes on create, with a policy that reads secrets", ok([jwt(before=None), held("terraform")]))
check("a role bound by sub passes", ok([jwt(before=None, bound_claims={"sub": "repo:PeteDio-Labs/petedio-pm:ref:refs/heads/main"}), held("terraform")]))
check("a new role with a policy the plan does not hold is refused", no(jwt(before=None)))
GRANTS = (("writes policies", P(("sys/policies/acl/*", ["update"]))), ("signs a certificate", P(("ssh-client-signer/sign/deploy-x", ["update"]))),
                  ("reads kv/admin", P(("kv/data/admin/*", ["read"]))), ("mints a token", P(("auth/token/create/claude-ops", ["update"]))),
                  ("takes a snapshot", P(("sys/storage/raft/snapshot", ["read"]))), ("the guard cannot read", 'path "x" { policy = "write" }'))
for why, text in GRANTS:
    check("a new role may not attach a held policy that %s" % why, no([jwt(before=None), held("terraform", text)]))
    check("a role may not gain a held policy that %s" % why, no([jwt(token_policies=["terraform", "ansible"]), held("ansible", text)]))
check("a role keeps a privileged policy it already had", ok(jwt(token_ttl=300, token_max_ttl=300)))
for sub in ("repo:PeteDio-Labs/petedio-pm:pull_request", "repo:PeteDio-Labs/petedio-pm:environment:any", "repo:petedillo/scratch:pull_request"):
    check("a sub of %s is refused: any branch could sign in" % sub.split(":", 2)[2], no([jwt(before=None, bound_claims={"sub": sub}), held("terraform")]))
for k, v in (("repository", "PeteDio-Labs/reflex"), ("workflow_ref", IAC + "/.github/workflows/other.yml@refs/heads/main")):
    check("an update may not move %s" % k, no(jwt(bound_claims=dict(JWT["bound_claims"], **{k: v}))))
check("an update may not swap a workflow binding for a sub",
      no(jwt(bound_claims={"sub": "repo:PeteDio-Labs/petedio-iac:ref:refs/heads/main"})))
for attr in ("token_ttl", "token_max_ttl"):
    check("a new role with no %s is refused" % attr, no([jwt(before=None, **{attr: 0}), held("terraform")]))
    check("an update may not unset %s" % attr, no(jwt(**{attr: 0})))
    check("an update may not raise %s" % attr, no(jwt(**{attr: 900})))
check("an update may shorten a token's life", ok(jwt(token_ttl=300, token_max_ttl=300)))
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


def approle_new(**kw):
    return approle(before=None, role_id=None, unknown={"role_id": True}, **kw)


def run_conf(changes, expressions):
    """Run the gate with a configuration that declares the AppRole and what its code sets."""
    global CONF
    keep = CONF
    CONF = dict(keep, root_module={"resources": keep["root_module"]["resources"] + [
        {"address": "vault_approle_auth_backend_role.a", "mode": "managed", "type": "vault_approle_auth_backend_role",
         "provider_config_key": "vault", "expressions": expressions}]})
    try:
        return run(changes)
    finally:
        CONF = keep


def approle(before=AR, unknown=None, **kw):
    return rc("vault_approle_auth_backend_role.a", "vault_approle_auth_backend_role", ["update"] if before else ["create"], dict(AR, **kw), before, unknown)


check("an AppRole role with its addresses and policy passes", ok(approle()))
check("an AppRole role may narrow its addresses", ok(approle(token_bound_cidrs=["192.168.50.247/32"])))
code, out = run_conf([approle_new(), held("ansible")], {"role_name": {"constant_value": "ansible"}})
check("a new AppRole role passes when Vault makes its id", code == 0 and "REFUSED" not in out, out)
code, out = run_conf([approle_new(), held("ansible")], {"role_name": {"constant_value": "ansible"}, "role_id": {"references": ["vault_policy.x.id"]}})
check("a new AppRole whose code sets a role_id that is unknown until apply is refused", code == 1 and "role_id is set in code" in out, out)
check("a new AppRole with no configuration in the plan is refused", no([approle_new(), held("ansible")]))
check("an AppRole update may not unset token_num_uses", no(approle(before=dict(AR, token_num_uses=1))))
check("a second address under a live AppRole's name is refused",
      no([rc("vault_approle_auth_backend_role.helper", "vault_approle_auth_backend_role", ["create"],
             dict(AR, role_id=None, secret_id_bound_cidrs=["10.0.0.0/16"]), None, {"role_id": True}),
          rc("vault_approle_auth_backend_role.a", "vault_approle_auth_backend_role", ["no-op"], AR, AR), held("ansible")]))
for attr, was, now in (("secret_id_ttl", 600, 0), ("secret_id_ttl", 600, 601), ("secret_id_num_uses", 1, 0), ("secret_id_num_uses", 1, 2)):
    check("an AppRole update may not take %s from %d to %d" % (attr, was, now), no(approle(before=dict(AR, **{attr: was}), **{attr: now})))
check("an AppRole update may shorten secret_id_ttl", ok(approle(secret_id_ttl=600)))
check("an AppRole update may not unset token_ttl", no(approle(token_ttl=0)))
check("an AppRole update may not raise token_max_ttl", no(approle(token_max_ttl=7200)))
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


def trole_new(**kw):
    return trole(before=None, **kw)


def trole(before=TR, **kw):
    return rc("vault_token_auth_backend_role.t", "vault_token_auth_backend_role", ["update"] if before else ["create"], dict(TR, **kw), before)


check("a token role that keeps its policies passes", ok(trole(token_explicit_max_ttl=5184000)))
check("a new token role that lists its policies passes", ok([trole_new(), held("claude-ops")]))
check("a second address under a live token role's name is refused",
      no([rc("vault_token_auth_backend_role.two", "vault_token_auth_backend_role", ["create"], dict(TR, allowed_policies=["claude-ops", "terraform"])),
          rc("vault_token_auth_backend_role.t", "vault_token_auth_backend_role", ["no-op"], TR, TR), held("claude-ops"), held("terraform")]))
check("a token role update may not drop its explicit cap", no(trole(token_explicit_max_ttl=0)))
check("a token role update may not raise its explicit cap", no(trole(token_explicit_max_ttl=7776001)))
check("a token role update may not raise its period", no(trole(token_period=604801)))
check("a token role update may not flip orphan", no(trole(orphan=False)))
check("a token role update may not turn renewable on", no(trole(before=dict(TR, renewable=False))))
check("a role update may not turn token_no_default_policy off", no(approle(before=dict(AR, token_no_default_policy=True))))
LIM = 'path "auth/token/create/claude-ops" {\n  capabilities = ["update"]\n%s}'
code, out = run([rc("vault_policy.claude_ops_reissue", "vault_policy", ["update"], {"name": "claude-ops-reissue", "policy": LIM % ""},
                    {"name": "claude-ops-reissue", "policy": LIM % '  required_parameters = ["explicit_max_ttl"]\n  allowed_parameters = {\n    "explicit_max_ttl" = ["2160h"]\n  }\n'})])
check("the log prints a parameter limit that a policy drops",
      'update [allowed_parameters = { "explicit_max_ttl" = [ "2160h" ] }; required_parameters = [ "explicit_max_ttl" ]] -> update' in out, out)
code, out = run([trole_new(allowed_policies=["p%d" % n for n in range(40)])] + [held("p%d" % n) for n in range(40)])
check("the log prints a long list in full", '"p39"' in out, out)
check("a token role update may not drop disallowed_policies", no(trole(before=dict(TR, disallowed_policies=["root"]))))
check("a token role update may shorten its cap", ok(trole(token_explicit_max_ttl=86400)))
check("a new token role with no explicit cap is refused", no([trole_new(token_explicit_max_ttl=0), held("claude-ops")]))
for why, text in GRANTS:
    check("a new AppRole may not attach a held policy that %s" % why, no([approle_new(), held("ansible", text)]))
    check("a new token role may not allow a held policy that %s" % why, no([trole_new(), held("claude-ops", text)]))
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
check("a deploy SSH role that sets the four provider-computed fields to their inert values passes",
      ok(ssh(algorithm_signer="default", not_before_duration="30", allowed_domains_template=False)))
check("a deploy SSH role whose port is unknown until apply passes, because a ca role ignores it",
      ok(rc("vault_ssh_secret_backend_role.deploy_x", "vault_ssh_secret_backend_role", ["create"], dict(SSH, port=None), None, {"port": True})))
check("a deploy SSH role that is not a ca role is still refused with a port set",
      no(ssh(key_type="otp", port=2222)))
for attr in ("allowed_extensions", "allow_user_key_ids", "algorithm_signer", "not_before_duration"):
    check("an SSH role whose %s is unknown until apply is refused" % attr,
          no(rc("vault_ssh_secret_backend_role.deploy_x", "vault_ssh_secret_backend_role", ["create"], dict(SSH, **{attr: None}), None, {attr: True})))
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
code, out = run([jwt(token_policies=["terraform", "ansible"]), held("ansible")])
check("the log prints an attached policy that is added", "token_policies: ['terraform'] -> ['terraform', 'ansible']" in out, out)

# overlaps().
for path, prefix, want in (("sys/storage/raft/snapshot", ("sys", "storage"), True), ("system/x", ("sys",), False), ("secret/sys/x", ("sys",), False),
                           ("+/storage/x", ("sys", "storage"), True), ("sy*", ("sys", "storage"), True), ("sys/*", ("sys", "raw"), True),
                           ("sys/health", ("sys", "raw"), False), ("sys", ("sys", "raw"), False), ("cubbyhole/x", ("cubbyhole",), True)):
    check("overlaps(%r, %r) is %s" % (path, prefix, want), g.overlaps(path, prefix) is want)

FILE = {"type": "file", "path": "file2", "options": {"file_path": "/opt/vault/logs/vault_audit2.log"}}
check("a second file audit device under the log directory passes", ok(audit(**FILE)))
for why, opts in (("a path outside the log directory", {"file_path": "/etc/cron.d/x.log"}), ("a path that climbs out", {"file_path": "/opt/vault/logs/../x.log"}),
                  ("no path", {}), ("a world-readable mode", {"file_path": "/opt/vault/logs/a.log", "mode": "0666"}),
                  ("a prefix", {"file_path": "/opt/vault/logs/a.log", "prefix": "x"})):
    check("a file audit device with %s is refused" % why, no(audit(type="file", path="file2", options=opts)))
check("a second address under a live audit device's path is refused",
      no([audit(), rc("vault_audit.old", "vault_audit", ["no-op"], {"type": "file", "path": "syslog", "options": {}}, {"type": "file", "path": "syslog", "options": {}})]))

# A policy create states allow_overwrite false, because the provider defaults it to true and plans it unknown (PET-1152).
AO = lambda after, unk: rc("vault_policy.ao", "vault_policy", ["create"], dict({"name": "ci-cache", "policy": P(("kv/data/iac/minio", ["read"]))}, **after), None, unk)
check("a new policy that sets allow_overwrite false passes", ok(AO({"allow_overwrite": False}, {})))
check("a new policy whose allow_overwrite is unknown until apply is refused", no(AO({}, {"allow_overwrite": True})))
check("a new policy with allow_overwrite true is refused", no(AO({"allow_overwrite": True}, {})))

# Claude's home deploy (PET-1152): the three real resources of vault-config/hippocampus-cd.tf, applied together.
HC_POL = P(("kv/data/services/hippocampus", ["read"]), ("ssh-client-signer/sign/deploy-hippocampus", ["update"]))
HC_JWT = dict(JWT, role_name="deploy-hippocampus", token_policies=["deploy-hippocampus"], token_ttl=900, token_max_ttl=900,
              bound_claims={"repository": "PeteDio-Labs/hippocampus", "ref": "refs/heads/main", "event_name": "push,workflow_dispatch",
                            "workflow_ref": "PeteDio-Labs/hippocampus/.github/workflows/deploy.yml@refs/heads/main"})
HC = lambda **kw: [ssh(name="deploy-hippocampus", allowed_users="deploy-hippocampus", default_user="deploy-hippocampus"),
                   pol("deploy-hippocampus", HC_POL, actions=("create",)),
                   rc("vault_jwt_auth_backend_role.hc", "vault_jwt_auth_backend_role", ["create"], dict(HC_JWT, **kw), None)]
check("the hippocampus deploy identity (ssh role, policy, jwt role) passes the protected apply", ok(HC()))
check("the hippocampus deploy role bound to another repository is refused", no(HC(bound_claims=dict(HC_JWT["bound_claims"], repository="PeteDio-Labs/other"))))
check("the hippocampus deploy role bound to another workflow file may not gain the signing policy",
      no(HC(bound_claims=dict(HC_JWT["bound_claims"], workflow_ref="PeteDio-Labs/hippocampus/.github/workflows/other.yml@refs/heads/main"))))
check("the hippocampus deploy role with no token_max_ttl is refused", no(HC(token_max_ttl=None)))

# The log tap's deploy identity (PET-1203): a signing policy and no kv path.
MD_POL = P(("ssh-client-signer/sign/deploy-medulla", ["update"]))
MD_JWT = dict(JWT, role_name="deploy-medulla", token_policies=["deploy-medulla"], token_ttl=900, token_max_ttl=900,
              bound_claims={"repository": "PeteDio-Labs/medulla", "ref": "refs/heads/main", "event_name": "push,workflow_dispatch",
                            "workflow_ref": "PeteDio-Labs/medulla/.github/workflows/deploy.yml@refs/heads/main"})
MD = lambda **kw: [ssh(name="deploy-medulla", allowed_users="deploy-medulla", default_user="deploy-medulla"),
                   pol("deploy-medulla", MD_POL, actions=("create",)),
                   rc("vault_jwt_auth_backend_role.md", "vault_jwt_auth_backend_role", ["create"], dict(MD_JWT, **kw), None)]
check("the medulla deploy identity (ssh role, policy, jwt role) passes the protected apply", ok(MD()))
check("the medulla deploy role bound to another repository is refused", no(MD(bound_claims=dict(MD_JWT["bound_claims"], repository="PeteDio-Labs/other"))))
check("the medulla deploy role bound to another workflow file may not gain the signing policy",
      no(MD(bound_claims=dict(MD_JWT["bound_claims"], workflow_ref="PeteDio-Labs/medulla/.github/workflows/other.yml@refs/heads/main"))))
check("the medulla deploy role with no token_max_ttl is refused", no(MD(token_max_ttl=None)))

# CHG-0029, PET-1261: the run map is the one claim_mappings value the protected gate accepts.
RM = dict(g.RUN_CLAIMS)
check("a role update that adds the run claim map passes the protected apply", ok([jwt(claim_mappings=RM), held("terraform")]))
check("a claim map with another source claim is refused", no([jwt(claim_mappings=dict(RM, repository="repository")), held("terraform")]))
check("a claim map that renames a target key is refused", no([jwt(claim_mappings=dict(RM, sha="policy")), held("terraform")]))
check("an update that drops the run claim map is refused", no([jwt(before=dict(JWT, claim_mappings=RM)), held("terraform")]))

# Signing grants for roles that are not deploy-* (PET-1357). lab-action-read's lab-runner grant has no row.
SIGN = lambda r: ("ssh-client-signer/sign/" + r, ["update"])
check("search-cd may keep signing search-deploy", ok(pol("search-cd", P((K + "data/services/search", ["read"]), SIGN("search-deploy")))))
check("lab-window may sign lab-runner and lab-patch", ok(pol("lab-window", P(SIGN("lab-runner"), SIGN("lab-patch")))))
check("lab-window may drop lab-runner and keep lab-patch", ok(pol("lab-window", P(SIGN("lab-patch")))))
check("lab-action-read may sign lab-read", ok(pol("lab-action-read", P(SIGN("lab-read")))))
for who, role in (("search-cd", "lab-runner"), ("search-cd", "pedro"), ("lab-window", "search-deploy"), ("lab-action-read", "lab-patch"),
                  ("lab-action-read", "lab-runner"), ("ci-cache", "lab-read")):
    check("%s may not sign %s" % (who, role), no(pol(who, P(SIGN(role)))))
for who, role in (("search-cd", "search-deploy"), ("lab-action-read", "lab-read")):
    check("a new role may not attach %s with its signing grant" % who, no([jwt(before=None), held("terraform", P(SIGN(role)))]))

for who, role in (("search-cd", "search-deploy"), ("lab-action-read", "lab-read")):
    for extra in ((K + "data/iac/minio", ["update"]), ("ssh-client-signer/sign/deploy-plane", ["update"])):
        check("%s keeps its signing grant and may not add %s" % (who, extra[0]), no(pol(who, P(SIGN(role), extra))))
check("lab-action-read keeps its plain reads beside the signing grant",
      ok(pol("lab-action-read", P(SIGN("lab-read"), ("sys/policies/acl", ["list"]), ("auth/jwt-github/role", ["list"])))))

# A policy with a grant row is judged with the roles that hold it (PET-1357).
def holds(kind, role, policy, actions=("no-op",)):
    typ = {"jwt": "vault_jwt_auth_backend_role", "approle": "vault_approle_auth_backend_role",
           "token": "vault_token_auth_backend_role"}[kind]
    doc = {"role_name": role, ("allowed_policies" if kind == "token" else "token_policies"): [policy]}
    return rc(typ + ".h_" + role.replace("-", "_"), typ, list(actions), None if "delete" in actions else doc, doc)


RAFT = ("sys/storage/raft/snapshot", ["read"])
for who, row, kind, role in (("search-cd", SIGN("search-deploy"), "jwt", "search-cd"), ("lab-window", SIGN("lab-patch"), "jwt", "lab-window-dispatch"),
                             ("lab-action-read", SIGN("lab-read"), "jwt", "lab-action-read"), ("vault-snapshot", RAFT, "approle", "vault-snapshot")):
    check("%s keeps its row beside its own role" % who, ok([pol(who, P(row)), holds(kind, role, who)]))
    for other in ("jwt", "approle", "token"):
        check("%s may not use its row while another %s role holds it" % (who, other), no([pol(who, P(row)), holds(other, "other", who)]))
check("a holder that the plan deletes still counts", no([pol("search-cd", P(SIGN("search-deploy"))), holds("jwt", "other", "search-cd", ("delete",))]))
dropping = rc("vault_jwt_auth_backend_role.h_other", "vault_jwt_auth_backend_role", ["update"],
              dict(JWT, role_name="other", token_policies=["ci-read"]), dict(JWT, role_name="other", token_policies=["ci-read", "search-cd"]))
check("a holder that drops the policy in the same plan still counts",
      "GRANT_HOLDERS" in run([pol("search-cd", P(SIGN("search-deploy"))), dropping])[1])
for who in ("deploy-medulla", "deploy-hippocampus"):
    check("%s may not use its row while another role holds it" % who,
          no([pol(who, P(SIGN(who))), holds("jwt", "other", who)]))
    check("%s keeps its row beside its own role" % who, ok([pol(who, P(SIGN(who))), holds("jwt", who, who)]))
check("a policy that uses no row may be held by another role",
      ok([pol("search-cd", P((K + "data/services/search", ["read"]))), holds("jwt", "other", "search-cd")]))

# An update that only narrows who signs in (PET-1357).
C = dict(JWT["bound_claims"])
LOOSE = {k: v for k, v in C.items() if k != "workflow_ref"}
SUBS = "repo:PeteDio-Labs/a:ref:refs/heads/main,repo:PeteDio-Labs/b:ref:refs/heads/main"
ONE = "repo:PeteDio-Labs/a:ref:refs/heads/main"
check("an update that adds a workflow_ref claim passes", ok([jwt(before=dict(JWT, bound_claims=LOOSE)), held("terraform")]))
check("an update that adds a workflow_ref on a branch is refused",
      no([jwt(before=dict(JWT, bound_claims=LOOSE), bound_claims=dict(C, workflow_ref=C["workflow_ref"].replace("heads/main", "heads/x"))), held("terraform")]))
check("an update that drops one sub of two passes",
      ok([jwt(before=dict(JWT, bound_claims=dict(C, sub=SUBS)), bound_claims=dict(C, sub=ONE)), held("terraform")]))
check("an update that adds a second sub is refused",
      no([jwt(before=dict(JWT, bound_claims=dict(C, sub=ONE)), bound_claims=dict(C, sub=SUBS)), held("terraform")]))
check("an update that swaps a sub is refused",
      no([jwt(before=dict(JWT, bound_claims=dict(C, sub=ONE)), bound_claims=dict(C, sub=ONE.replace("/a:", "/b:"))), held("terraform")]))
check("an update that empties a sub is refused",
      no([jwt(before=dict(JWT, bound_claims=dict(C, sub=SUBS)), bound_claims=dict(C, sub="")), held("terraform")]))
check("an update that removes a claim is still refused", no([jwt(bound_claims=LOOSE), held("terraform")]))

# SSH role fields the provider fills in when the code leaves them out (PET-1357).
def made(expressions, unknown):
    """Create a deploy SSH role whose configuration sets `expressions`."""
    global CONF
    keep = CONF
    if expressions is not None:
        CONF = dict(keep, root_module={"resources": keep["root_module"]["resources"] + [
            {"address": "vault_ssh_secret_backend_role.d", "mode": "managed", "type": "vault_ssh_secret_backend_role",
             "provider_config_key": "vault", "expressions": expressions}]})
    try:
        after = {k: v for k, v in SSH.items() if k not in unknown}
        code, out = run([rc("vault_ssh_secret_backend_role.d", "vault_ssh_secret_backend_role", ["create"], after, None, {k: True for k in unknown})])
        return code == 0 and "REFUSED" not in out
    finally:
        CONF = keep


ALL = list(g.SSH_COMPUTED)
check("a new SSH role that leaves the computed fields out passes", made({"name": {}}, ALL))
for attr in ALL:
    check("a new SSH role whose code sets %s, unknown until apply, is refused" % attr, not made({"name": {}, attr: {}}, ALL))
check("computed fields are not excused when the plan holds no configuration for the role", not made(None, ALL))
check("another unknown field is still refused beside them", not made({"name": {}}, ALL + ["allowed_extensions"]))

print("protected guard tests: ran %d checks, %d failed" % (ran, len(failures)))
sys.exit(1 if failures or ran < 340 else 0)
